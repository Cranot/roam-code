"""Source-level module use. In particular, TS syntax need not create a runtime edge."""

from __future__ import annotations

import re
from collections import defaultdict

from roam.parser_pack import get_parser


def _named(node, kind):
    return next((child for child in node.named_children if child.type == kind), None)


def _has_type_modifier(node):
    return any(child.type == "type" for child in node.children)


def _type_context(node, *, skip_imports=False):
    while node.parent is not None:
        parent = node.parent
        if skip_imports and parent.type == "import_statement":
            return True
        if parent.type in {
            "type_annotation",
            "type_query",
            "type_arguments",
            "type_alias_declaration",
            "interface_declaration",
            "implements_clause",
            "ambient_declaration",
            "type_predicate",
            "type_parameter",
            "type_parameters",
            "index_signature",
        }:
            return True
        if parent.type in {"as_expression", "satisfies_expression"} and parent.named_children[0] != node:
            return True
        node = parent
    return False


def _import_bindings(clause):
    names = []
    for item in clause.named_children:
        if item.type == "identifier":
            names.append(item.text)
        elif item.type == "namespace_import":
            names.append(item.named_children[-1].text)
        elif item.type == "named_imports":
            for spec in item.named_children:
                if spec.type != "import_specifier" or _has_type_modifier(spec):
                    continue
                local = spec.child_by_field_name("alias") or spec.child_by_field_name("name")
                if local is not None:
                    names.append(local.text)
    return names


_FUNCTIONS = {
    "function_declaration",
    "function_expression",
    "generator_function",
    "generator_function_declaration",
    "arrow_function",
    "method_definition",
}
_BLOCKS = {"statement_block", "for_statement", "for_in_statement", "catch_clause", "switch_body"}


def _scope(node, block_scoped=False):
    while node.parent is not None and node.type not in _FUNCTIONS and not (block_scoped and node.type in _BLOCKS):
        node = node.parent
    return node.start_byte, node.end_byte


def _pattern_names(pattern):
    if pattern is None:
        return
    if pattern.type in {"identifier", "type_identifier", "shorthand_property_identifier_pattern"}:
        yield pattern
    elif pattern.type in {"object_pattern", "array_pattern", "rest_pattern"}:
        for child in pattern.named_children:
            yield from _pattern_names(child)
    elif pattern.type == "pair_pattern":
        yield from _pattern_names(pattern.child_by_field_name("value"))
    elif pattern.type in {"assignment_pattern", "object_assignment_pattern"}:
        yield from _pattern_names(pattern.child_by_field_name("left"))


def _shadow_binding(node):
    if (
        node.parent is not None
        and node.parent.type == "formal_parameters"
        and node.type not in {"required_parameter", "optional_parameter"}
    ):
        return node, _scope(node)
    if node.type in {"required_parameter", "optional_parameter"}:
        return node.child_by_field_name("pattern"), _scope(node)
    if node.type == "arrow_function":
        return node.child_by_field_name("parameter"), _scope(node)
    if node.type == "catch_clause":
        return node.child_by_field_name("parameter"), _scope(node, True)
    if node.type == "variable_declarator":
        return node.child_by_field_name("name"), _scope(node, node.parent.type != "variable_declaration")
    if node.type == "for_in_statement" and node.child_by_field_name("kind") is not None:
        return node.child_by_field_name("left"), _scope(node, node.child_by_field_name("kind").type != "var")
    if node.type in {
        "function_declaration",
        "generator_function_declaration",
        "class_declaration",
        "enum_declaration",
        "internal_module",
    }:
        return node.child_by_field_name("name"), _scope(node.parent, True)
    if node.type in {"function_expression", "generator_function", "class"}:
        return node.child_by_field_name("name"), (node.start_byte, node.end_byte)
    return None, None


def _reference_kind(node):
    parent = node.parent
    if _type_context(node, skip_imports=True):
        return None
    if parent.type == "export_specifier":
        statement = parent.parent.parent
        if (
            parent.child_by_field_name("name") != node
            or _has_type_modifier(parent)
            or _has_type_modifier(statement)
            or statement.child_by_field_name("source") is not None
        ):
            return None
        # A TS re-export can forward a type from another module.
        return "unknown"
    if parent.type in {"jsx_opening_element", "jsx_closing_element", "jsx_self_closing_element"}:
        if node.text[:1].islower():
            return None
    return "value_import"


def _binding_scope(name):
    """Find a declaration binding this exact identifier, including nested patterns."""
    pattern = name
    parent = pattern.parent
    while parent is not None:
        if parent.type == "pair_pattern":
            if parent.child_by_field_name("value") != pattern:
                return None
        elif parent.type in {"assignment_pattern", "object_assignment_pattern"}:
            if parent.child_by_field_name("left") != pattern:
                return None
        elif parent.type not in {"object_pattern", "array_pattern", "rest_pattern"}:
            break
        pattern = parent
        parent = pattern.parent
    if parent is None:
        return None
    owner = pattern if parent.type == "formal_parameters" else parent
    declared, scope = _shadow_binding(owner)
    return scope if declared == pattern else None


def _binding_uses(root, names, source):
    """Resolve local references to this region's imported names, respecting nested bindings."""
    refs = defaultdict(list)
    shadows = defaultdict(list)
    binding_positions = set()
    jsx = False
    # Locate spellings in bytes, then prove their syntactic role on the tree.
    # A name inside a string, property or longer identifier cannot qualify.
    # Longer alternatives first also handles non-ASCII names with shared prefixes.
    words = b"|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))
    tokens = re.compile(rb"(?<![\w$])(?:" + words + rb")(?![\w$])|<")
    for match in tokens.finditer(source):
        start, end = match.span()
        if jsx and source[start:end] == b"<":
            continue
        node = root.descendant_for_byte_range(start, end)
        if node is None:
            continue
        if source[start:end] == b"<":
            while node is not None and node.start_byte == start:
                if node.type in {"jsx_opening_element", "jsx_self_closing_element", "jsx_fragment"}:
                    jsx = True
                    break
                node = node.parent
            continue
        if node.start_byte != start or node.end_byte != end or node.text != source[start:end]:
            continue
        if node.type in {"identifier", "type_identifier", "shorthand_property_identifier_pattern"}:
            scope = _binding_scope(node)
            if scope is not None:
                shadows[node.text].append(scope)
                binding_positions.add(start)
        if node.type in {"identifier", "shorthand_property_identifier"}:
            kind = _reference_kind(node)
            if kind:
                refs[node.text].append((start, kind))
    used = {}
    for name, sites in refs.items():
        kinds = {
            kind for at, kind in sites if at not in binding_positions and not any(a <= at < b for a, b in shadows[name])
        }
        if kinds:
            used[name] = "value_import" if "value_import" in kinds else "unknown"
    return used, jsx, shadows


def _mock_import(node, mock_receivers):
    if node is None:
        return False
    expr = node
    while expr.parent and expr.parent.type in {
        "parenthesized_expression",
        "as_expression",
        "non_null_expression",
        "satisfies_expression",
    }:
        expr = expr.parent
    args = expr.parent
    if (
        args is None
        or args.type != "arguments"
        or next((c for c in args.named_children if c.type != "comment"), None) != expr
    ):
        return False
    func = args.parent.child_by_field_name("function")
    if func is None or func.type != "member_expression":
        return False
    receiver = func.child_by_field_name("object")
    method = func.child_by_field_name("property")
    return (
        receiver is not None
        and method is not None
        and receiver.text in mock_receivers
        and method.text in {b"mock", b"doMock", b"unmock", b"doUnmock"}
    )


def _substitute_imports(content, grammar, spans):
    substitute = bytearray(content)
    for start, end in spans:
        substitute[start:end] = b"$" + bytes(ch if ch in (10, 13) else 32 for ch in content[start + 1 : end])
    return get_parser(grammar).parse(bytes(substitute))


# Start with a literal prefix for fast scanning. AST token bounds below
# exclude identifiers ending in "import" and property accesses.
_INLINE_IMPORT = re.compile(rb"""import\s*\(\s*(['"])([^'"\r\n\\]+)\1\s*\)(?=\s*\.)""")
_LOADER_IMPORT = re.compile(rb"""import\s*\(\s*(['"])([^'"\r\n\\]+)\1\s*\)(?=\s*>\s*\(\s*\))""")


def _inline_calls(source, root):
    """Find literal import operands, excluding comments, strings and obj.import()."""
    for match in _INLINE_IMPORT.finditer(source):
        start = match.start()
        token = root.descendant_for_byte_range(start, start + 1)
        if token is not None and token.start_byte == start and token.type == "import":
            yield match, token


def _type_query_operand(member):
    """typeof import("m").f<T> queries f's value, while T is still a type."""
    parent = member.parent
    if (
        parent is not None
        and parent.type == "instantiation_expression"
        and parent.child_by_field_name("function") == member
    ):
        parent = parent.parent
    return parent is not None and parent.type == "type_query"


def _type_qualifier(root, start):
    token = root.descendant_for_byte_range(start, start + 1)
    if token is None or token.start_byte != start or token.type != "identifier" or token.text != b"$":
        return None
    member = token.parent
    if member is not None and (
        member.type == "nested_type_identifier" or (member.type == "member_expression" and _type_query_operand(member))
    ):
        # This grammar accepts a < $.x && b > (c) as two intersection
        # operators. Keep the original value comparison in that case.
        context = member.parent
        while context is not None:
            if context.type == "type_arguments":
                if b"&&" in context.text or b"||" in context.text:
                    return None
                break
            context = context.parent
        return member
    return None


def _loader_type_query(root, start):
    """Confirm the substituted operand is the type of a zero-argument generic call."""
    operand = root.descendant_for_byte_range(start, start + 1)
    if operand is None or operand.text != b"$" or operand.start_byte != start:
        return False
    query = operand.parent
    if query is None or query.type != "type_query":
        return False
    types = query.parent
    if types is None or types.type != "type_arguments" or types.named_child_count != 1:
        return False
    call = types.parent
    return call is not None and call.type == "call_expression" and call.child_by_field_name("type_arguments") == types


def recover_import_type_tree(source, grammar, tree):
    """Repair TS postfix import types and ambiguous comparison trees for indexing.

    The module-use scan can temporarily substitute runtime imports too. The
    index needs their actual calls. Commit only confirmed type qualifiers and
    require a clean final parse. Callers keep the original bytes for evidence.
    """
    if grammar not in {"typescript", "tsx"} or b"import" not in source:
        return tree
    spans = set()
    for match, token in _inline_calls(source, tree.root_node):
        if not tree.root_node.has_error:
            while token is not None and token.type != "binary_expression":
                token = token.parent
            if token is None:
                continue
        spans.add(match.span())
    # Some grammars read loader<typeof import("m")>() as comparisons.
    # The empty argument list rules out a parenthesized comparison operand.
    loaders = set()
    if tree.root_node.has_error:
        for match in _LOADER_IMPORT.finditer(source):
            start = match.start()
            token = tree.root_node.descendant_for_byte_range(start, start + 1)
            if token is not None and token.type == "import" and token.start_byte == start:
                loaders.add(match.span())
        spans.update(loaders)
    if not spans:
        return tree
    trial = _substitute_imports(source, grammar, spans)

    def confirmed(span):
        if span in loaders:
            return _loader_type_query(trial.root_node, span[0])
        return _type_qualifier(trial.root_node, span[0]) is not None

    typed = {span for span in spans if confirmed(span)}
    if not typed:
        return tree
    if typed != spans:
        trial = _substitute_imports(source, grammar, typed)
    if trial.root_node.has_error or not all(confirmed(span) for span in typed):
        return tree
    return trial


def inline_type_imports(source, root):
    """Yield the original path and exactly one exported member, even after recovery."""
    for match in _INLINE_IMPORT.finditer(source):
        start = match.start()
        member = _type_qualifier(root, start)
        if member is None:
            token = root.descendant_for_byte_range(start, start + 1)
            if token is None or token.start_byte != start or token.type != "import":
                continue
            while token is not None and token.type == "import":
                token = token.parent
            if token is None or token.type != "call_expression" or token.end_byte != match.end():
                continue
            member = token.parent
            if member.type != "member_expression" or not _type_context(member):
                continue
            if member.parent.type == "member_expression":
                continue  # module.Namespace.Member needs namespace resolution
        name = member.child_by_field_name("name") or member.child_by_field_name("property")
        if name is not None and not name.is_missing:
            namespace = "value" if _type_query_operand(member) else "type"
            yield match[2].decode("utf-8", errors="replace"), name, namespace


def module_use_tree(content, grammar, tree, *, sites=None):
    """Disambiguate TypeScript import types in generics, preserving source offsets."""
    if grammar not in {"typescript", "tsx"} or b"import" not in content:
        return tree
    if sites is None:
        from roam.languages.js_imports import _module_nodes, _recover_imports, literal_module_call

        candidates = []
        for node in _module_nodes(content, tree.root_node):
            if node.type == "call_expression":
                _, form = literal_module_call(node)
                if form == "dynamic_import":
                    candidates.append((None, form, node, (node.start_byte, node.end_byte)))
        if tree.root_node.has_error:
            candidates.extend((None, form, None, span) for _, _, form, _, span in _recover_imports(content, tree, 0))
        sites = candidates
    spans = set()
    for _, form, node, span in sites:
        if form != "dynamic_import" or not span:
            continue
        if node is not None:
            args = node.child_by_field_name("arguments")
            if len([child for child in args.named_children if child.type != "comment"]) != 1:
                continue
            if not tree.root_node.has_error:
                context = node.parent
                while context is not None and context.type != "binary_expression":
                    context = context.parent
                if context is None:
                    continue
        spans.add(span)
    if not spans:
        return tree
    # get<typeof import("m")>("m") can be a comparison even in an error-free
    # grammar tree. Substitute only literal operands, then parse their context.
    return _substitute_imports(content, grammar, spans)


def region_module_uses(content, grammar, sfc, root, sites):
    """Annotate already-discovered sites; never extend the scanner's row population."""
    typed = grammar in {"typescript", "tsx"}
    resolved_sites = []
    for key, form, node, span in sites:
        if node is None and span and form == "import":
            at = root.descendant_for_byte_range(span[0], span[0] + 1)
            if at.parent is not None and at.parent.type == "import_statement" and at.parent.start_byte == span[0]:
                node = at.parent
        resolved_sites.append((key, form, node, span))
    sites = resolved_sites

    import_names = {}
    mock_receivers = {b"vi", b"vitest"}
    require_calls = any(form == "require" for _, form, _, _ in sites)
    for key, form, node, _ in sites:
        if form == "import" and node is not None:
            clause = _named(node, "import_clause")
            if clause is not None:
                import_names[node.start_byte] = _import_bindings(clause)
                if key[1] == "vitest":
                    named = _named(clause, "named_imports")
                    for spec in named.named_children if named else ():
                        if spec.type != "import_specifier" or _has_type_modifier(spec):
                            continue
                        name = spec.child_by_field_name("name")
                        if name is not None and name.text in {b"vi", b"vitest"}:
                            mock_receivers.add((spec.child_by_field_name("alias") or name).text)
    names = {name for items in import_names.values() for name in items}
    needed = names.copy() if typed else set()
    if require_calls:
        needed.add(b"require")
    used, jsx, shadows = _binding_uses(root, needed, content) if needed else ({}, False, {})
    for key, form, node, span in sites:
        if form in {"import_type", "export_type"}:
            kind = "explicit_type_only"
        elif form == "require":
            local = b"require" in names or (span and any(a <= span[0] < b for a, b in shadows.get(b"require", ())))
            kind = "unknown" if local else "commonjs_require"
        elif node is not None and _named(node, "import_require_clause") is not None:
            kind = "commonjs_require"
        elif form == "dynamic_import":
            at = root.descendant_for_byte_range(span[0], span[0] + 1) if span else None
            if typed and at is not None and _type_context(at):
                kind = "type_query"
            elif _mock_import(node, mock_receivers) or (typed and (at is None or root.has_error)):
                kind = "unknown"
            else:
                kind = "dynamic_import"
        elif node is None:
            kind = "unknown"
        elif form == "export":
            clause = _named(node, "export_clause")
            specs = [s for s in clause.named_children if s.type == "export_specifier"] if clause else []
            if specs and all(_has_type_modifier(s) for s in specs):
                kind = "inline_type_only"
            else:
                kind = "unknown" if typed and clause else "value_reexport"
        elif node.start_byte not in import_names:
            kind = "side_effect_import"
        else:
            bindings = import_names[node.start_byte]
            local_uses = {used.get(name) for name in bindings}
            clause = _named(_named(node, "import_clause"), "named_imports")
            if (
                not bindings
                and clause
                and any(s.type == "import_specifier" and _has_type_modifier(s) for s in clause.named_children)
            ):
                kind = "inline_type_only"
            elif not typed or "value_import" in local_uses:
                kind = "value_import"
            elif sfc or jsx or root.has_error or "unknown" in local_uses:
                kind = "unknown"
            else:
                kind = "elision_dependent"
        yield key, kind
