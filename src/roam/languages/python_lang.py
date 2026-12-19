from __future__ import annotations

from .base import LanguageExtractor
from .python_receivers import PythonMethodTargets

# Builtin type names that don't create real reference edges
_BUILTIN_TYPES = frozenset(
    {
        "int",
        "str",
        "float",
        "bool",
        "bytes",
        "None",
        "list",
        "dict",
        "set",
        "tuple",
        "type",
        "object",
    }
)


_DEFINITION_CONTAINERS = frozenset(
    {
        "block",
        "if_statement",
        "elif_clause",
        "else_clause",
        "for_statement",
        "while_statement",
        "try_statement",
        "except_clause",
        "finally_clause",
        "with_statement",
        "match_statement",
        "case_clause",
        "ERROR",
    }
)


_COMPREHENSION_NODES = frozenset(
    {"list_comprehension", "set_comprehension", "dictionary_comprehension", "generator_expression"}
)


def nested_function_definitions(body, *, include_classes=False):
    """Yield direct local definitions, crossing statement blocks but stopping at scope boundaries."""
    if body is None:
        return
    pending = list(reversed(body.named_children))
    while pending:
        node = pending.pop()
        definition = node.child_by_field_name("definition") if node.type == "decorated_definition" else node
        if definition is None:
            continue
        if definition.type == "function_definition" or (include_classes and definition.type == "class_definition"):
            yield definition, node
        elif definition.type in _DEFINITION_CONTAINERS:
            pending.extend(reversed(node.named_children))


class PythonExtractor(LanguageExtractor):
    """Full Python symbol and reference extractor."""

    VERSION = "3.10.0"

    @property
    def language_name(self) -> str:
        return "python"

    @property
    def file_extensions(self) -> list[str]:
        return [".py", ".pyi"]

    def extract_symbols(self, tree, source: bytes, file_path: str) -> list[dict]:
        symbols = []
        self._pending_inherits = []
        self.local_class_lines = set()
        dunder_all = self._find_dunder_all(tree.root_node, source)
        self._walk_node(tree.root_node, source, file_path, symbols, parent_name=None, dunder_all=dunder_all)
        return symbols

    def extract_references(self, tree, source: bytes, file_path: str) -> list[dict]:
        refs = []
        # Bindings are file-generation-local; reuse one body walk per scope.
        self._reference_bindings = {}
        self._local_functions = {}
        self._method_targets = PythonMethodTargets(tree.root_node)
        self._walk_refs(tree.root_node, source, file_path, refs, scope_name=None)
        # Add inheritance references collected during symbol extraction
        for info in getattr(self, "_pending_inherits", []):
            ref = self._make_reference(
                target_name=info["base_name"],
                kind="inherits",
                line=info["line"],
                source_name=info["class_name"],
            )
            if (base := info.get("local_base")) is not None:
                # Imported bases of local classes must not bind to a same-named decoy.
                binding = self._method_targets.imported_binding(base)
                if binding is None:
                    continue
                ref["python_base_module"], ref["target_name"] = binding
                refs.append({**ref, "kind": "type_ref"})
            refs.append(ref)
        return refs

    def get_docstring(self, node, source: bytes) -> str | None:
        """Python docstring: first string child in body block."""
        body = node.child_by_field_name("body")
        if body is None:
            return None
        for child in body.children:
            if child.type == "expression_statement":
                for sub in child.children:
                    if sub.type == "string":
                        return self._extract_string_content(sub, source)
                break
            elif child.type == "string":
                return self._extract_string_content(child, source)
            elif child.type == "comment":
                continue
            else:
                break
        return None

    def _extract_string_content(self, string_node, source: bytes) -> str | None:
        """Extract content from a string node, handling both old and new grammar formats."""
        # New grammar: string has string_start, string_content, string_end children
        for child in string_node.children:
            if child.type == "string_content":
                return self.node_text(child, source).strip()
        # Fallback: use full text and strip quotes
        text = self.node_text(string_node, source)
        for q in ('"""', "'''", '"', "'"):
            if text.startswith(q) and text.endswith(q):
                return text[len(q) : -len(q)].strip()
        return text

    def _find_dunder_all(self, root, source: bytes) -> set[str] | None:
        """Parse __all__ = [...] and __all__ += [...] to determine explicit exports."""
        found: set[str] | None = None
        for child in root.children:
            node = child
            if child.type == "expression_statement":
                for sub in child.children:
                    if sub.type in ("assignment", "augmented_assignment"):
                        node = sub
                        break
                else:
                    continue
            if node.type == "assignment":
                left = node.child_by_field_name("left")
                right = node.child_by_field_name("right")
                if left and self.node_text(left, source) == "__all__" and right:
                    found = self._parse_all_list(right, source)
            elif node.type == "augmented_assignment":
                left = node.child_by_field_name("left")
                right = node.child_by_field_name("right")
                if left and self.node_text(left, source) == "__all__" and right:
                    extra = self._parse_all_list(right, source)
                    if found is None:
                        found = extra
                    else:
                        found.update(extra)
        return found

    def _parse_all_list(self, node, source: bytes) -> set[str]:
        names = set()
        if node.type == "list":
            for child in node.children:
                if child.type == "string":
                    content = self._extract_string_content(child, source)
                    if content:
                        names.add(content)
        return names

    def _get_decorators(self, node, source: bytes) -> list[str]:
        decorators = []
        for child in node.children:
            if child.type == "decorator":
                decorators.append(self.node_text(child, source))
        return decorators

    def _is_async_def(self, node) -> bool:
        """Detect ``async def`` on a function_definition (or its
        decorated_definition wrapper).

        Tree-sitter-python emits ``async`` as an *unnamed* keyword
        child of the function_definition node — distinct from the
        named ``def`` and identifier children. For decorated_definition
        wrappers we recurse into the inner function_definition.
        """
        # Drill into decorated_definition to find the inner function
        target = node
        if node.type == "decorated_definition":
            for child in node.children:
                if child.type == "function_definition":
                    target = child
                    break
        if target.type != "function_definition":
            return False
        for child in target.children:
            # ``async`` token comes before ``def`` in tree-sitter-python.
            # Stop scanning once we hit ``def`` to avoid misclassification
            # if anything in the body somehow shows up here.
            if not child.is_named:
                tok = child.type
                if tok == "async":
                    return True
                if tok == "def":
                    return False
        return False

    def _visibility(self, name: str) -> str:
        if name.startswith("__") and not name.endswith("__"):
            return "private"
        if name.startswith("_"):
            return "private"
        return "public"

    def _walk_node(self, node, source, file_path, symbols, parent_name, dunder_all):
        for child in node.children:
            if child.type == "function_definition":
                self._extract_function(child, source, file_path, symbols, parent_name, dunder_all)
            elif child.type == "class_definition":
                self._extract_class(child, source, file_path, symbols, parent_name, dunder_all)
            elif child.type == "decorated_definition":
                # The actual definition is a child of the decorated_definition
                for sub in child.children:
                    if sub.type == "function_definition":
                        self._extract_function(
                            sub, source, file_path, symbols, parent_name, dunder_all, decorator_node=child
                        )
                    elif sub.type == "class_definition":
                        self._extract_class(
                            sub,
                            source,
                            file_path,
                            symbols,
                            parent_name,
                            dunder_all,
                            decorator_node=child,
                        )
            elif child.type == "assignment":
                if parent_name is None:
                    # Module-level assignments
                    self._extract_assignment(child, source, symbols, dunder_all)
                else:
                    # Class-level assignments (properties)
                    self._extract_class_property(child, source, symbols, parent_name)
            elif child.type == "match_statement":
                # Python 3.10+ match/case — body block contains case_clause nodes;
                # each case_clause's body is in its "consequence" field (tree-sitter-python)
                match_body = child.child_by_field_name("body")
                container = match_body if match_body else child
                for sub in container.children:
                    if sub.type == "case_clause":
                        case_body = sub.child_by_field_name("consequence")
                        if case_body is None:
                            # fall back: last block child
                            for sub_child in reversed(sub.children):
                                if sub_child.type == "block":
                                    case_body = sub_child
                                    break
                        if case_body:
                            self._walk_node(case_body, source, file_path, symbols, parent_name, dunder_all)
            elif child.type == "expression_statement":
                for sub in child.children:
                    if sub.type == "assignment":
                        if parent_name is None:
                            self._extract_assignment(sub, source, symbols, dunder_all)
                        else:
                            self._extract_class_property(sub, source, symbols, parent_name)

    def _extract_function(
        self, node, source, file_path, symbols, parent_name, dunder_all, decorator_node=None, *, local=False
    ):
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = self.node_text(name_node, source)
        params = node.child_by_field_name("parameters")
        # Python pivot v12.4: detect ``async def`` by scanning the
        # node's leading non-named tokens. Tree-sitter-python emits
        # ``async`` as an unnamed keyword child of the function_definition
        # (or its decorated_definition wrapper) before the ``def`` token.
        is_async = self._is_async_def(decorator_node or node)
        sig_kw = "async def" if is_async else "def"
        sig = f"{sig_kw} {name}({self._params_text(params, source)})"
        ret = node.child_by_field_name("return_type")
        if ret:
            sig += f" -> {self.node_text(ret, source)}"

        decorators = self._get_decorators(decorator_node or node, source)
        if decorators:
            sig = "\n".join(decorators) + "\n" + sig

        is_method = bool(parent_name) and not local
        kind = "method" if is_method else "function"
        # @property decorated methods get their own kind for accurate search/dead-code
        if is_method and any(d.strip() == "@property" for d in decorators):
            kind = "property"
        # Pydantic validators: @validator / @field_validator / @root_validator / @model_validator
        elif is_method and any(
            d.lstrip("@").split("(")[0] in ("validator", "field_validator", "root_validator", "model_validator")
            for d in decorators
        ):
            kind = "validator"
        qualified = f"{parent_name}.{name}" if parent_name else name
        vis = "private" if local else self._visibility(name)
        is_exported = not local and self._is_exported(name, dunder_all)

        # Use decorator_node's range if present (includes decorators)
        outer = decorator_node or node
        symbols.append(
            self._make_symbol(
                name=name,
                kind=kind,
                line_start=outer.start_point[0] + 1,
                line_end=node.end_point[0] + 1,
                qualified_name=qualified,
                signature=sig,
                docstring=self.get_docstring(node, source),
                visibility=vis,
                is_exported=is_exported,
                parent_name=parent_name,
                is_async=is_async,
                decorators=",".join(decorators) if decorators else "",
            )
        )

        # Extract instance attributes from __init__ body (self.x = ...)
        body = node.child_by_field_name("body")
        if name == "__init__" and is_method:
            if body:
                self_name = self._detect_self_name(node)
                self._extract_init_attributes(
                    body,
                    source,
                    symbols,
                    parent_name,
                    dunder_all,
                    self_name,
                )

        for definition, wrapper in nested_function_definitions(body, include_classes=True):
            extract = self._extract_class if definition.type == "class_definition" else self._extract_function
            extract(
                definition,
                source,
                file_path,
                symbols,
                qualified,
                dunder_all,
                decorator_node=wrapper if wrapper != definition else None,
                local=True,
            )

    def _extract_class(
        self, node, source, file_path, symbols, parent_name, dunder_all, decorator_node=None, *, local=False
    ):
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = self.node_text(name_node, source)
        if local:
            self.local_class_lines.add(node.start_point.row + 1)

        # Build signature with bases
        bases = node.child_by_field_name("superclasses")
        sig = f"class {name}"
        if bases:
            bases_text = self.node_text(bases, source)
            # argument_list already includes parens
            if bases_text.startswith("("):
                sig += bases_text
            else:
                sig += f"({bases_text})"

        decorators = self._get_decorators(decorator_node or node, source)
        if decorators:
            sig = "\n".join(decorators) + "\n" + sig

        # Semantic kind: protocol > typeddict > dataclass > class
        kind = "class"
        if bases:
            for base_child in bases.children:
                if base_child.type == "identifier":
                    base_name = self.node_text(base_child, source)
                    if base_name == "Protocol":
                        kind = "protocol"
                        break
                    if base_name == "TypedDict":
                        kind = "typeddict"
                        break
                    if base_name == "NamedTuple":
                        kind = "namedtuple"
                        break
                elif base_child.type == "attribute":
                    attr = self.node_text(base_child, source)
                    if attr.endswith(".Protocol"):
                        kind = "protocol"
                        break
                    if attr.endswith(".TypedDict"):
                        kind = "typeddict"
                        break
                    if attr.endswith(".NamedTuple"):
                        kind = "namedtuple"
                        break
        if kind == "class":
            for d in decorators:
                if d.lstrip("@").split("(")[0].split(".")[-1] == "dataclass":
                    kind = "dataclass"
                    break

        qualified = f"{parent_name}.{name}" if parent_name else name
        vis = "private" if local else self._visibility(name)
        is_exported = not local and self._is_exported(name, dunder_all)

        outer = decorator_node or node
        symbols.append(
            self._make_symbol(
                name=name,
                kind=kind,
                line_start=outer.start_point[0] + 1,
                line_end=node.end_point[0] + 1,
                qualified_name=qualified,
                signature=sig,
                docstring=self.get_docstring(node, source),
                visibility=vis,
                is_exported=is_exported,
                parent_name=parent_name,
                decorators=",".join(decorators) if decorators else "",
            )
        )

        # Extract base class names for inheritance tracking
        bases_node = node.child_by_field_name("superclasses")
        if bases_node:
            for child in bases_node.children:
                if child.type == "identifier":
                    base_name = self.node_text(child, source)
                    if base_name:
                        self._pending_inherits.append(
                            {
                                "class_name": qualified,
                                "base_name": base_name,
                                "local_base": child if local else None,
                                "line": node.start_point[0] + 1,
                            }
                        )
                elif child.type == "attribute":
                    base_name = self.node_text(child, source)
                    if base_name:
                        # Use just the last part for matching (e.g. "enum.Enum" -> "Enum")
                        short_name = base_name.split(".")[-1]
                        self._pending_inherits.append(
                            {
                                "class_name": qualified,
                                "base_name": short_name,
                                "local_base": child if local else None,
                                "line": node.start_point[0] + 1,
                            }
                        )

        # Walk class body for methods and nested classes
        body = node.child_by_field_name("body")
        if body:
            self._walk_node(
                body, source, file_path, symbols, parent_name=qualified, dunder_all=set() if local else dunder_all
            )

    def _extract_assignment(self, node, source, symbols, dunder_all):
        left = node.child_by_field_name("left")
        if left is None:
            return
        name = self.node_text(left, source)
        # Skip dunder assignments and complex targets
        if "." in name or "[" in name:
            return
        if name == "__all__":
            return

        right = node.child_by_field_name("right")
        sig = f"{name} = {self.node_text(right, source)[:80]}" if right else name

        # Check if it looks like a constant (ALL_CAPS)
        kind = "constant" if name.isupper() or (name.upper() == name and "_" in name) else "variable"

        # TypeVar / ParamSpec / TypeVarTuple assignments get their own kind
        if right is not None and right.type == "call":
            func_node = right.child_by_field_name("function")
            if func_node is not None:
                func_name = self.node_text(func_node, source)
                if func_name in ("TypeVar", "ParamSpec", "TypeVarTuple"):
                    kind = "typevar"

        symbols.append(
            self._make_symbol(
                name=name,
                kind=kind,
                line_start=node.start_point[0] + 1,
                line_end=node.end_point[0] + 1,
                signature=sig,
                visibility=self._visibility(name),
                is_exported=self._is_exported(name, dunder_all),
            )
        )

    def _extract_class_property(self, node, source, symbols, parent_name):
        """Extract a class-level assignment as a property symbol."""
        left = node.child_by_field_name("left")
        if left is None:
            return
        name = self.node_text(left, source)
        # Skip complex targets (self.x, a.b, a[0])
        if "." in name or "[" in name:
            return
        if name == "__all__":
            return

        # __slots__ = ('x', 'y') — emit one property per slot name instead of __slots__ itself
        if name == "__slots__":
            right = node.child_by_field_name("right")
            if right and right.type in ("tuple", "list"):
                for slot_child in right.children:
                    if slot_child.type == "string":
                        slot_name = self._extract_string_content(slot_child, source)
                        if slot_name:
                            symbols.append(
                                self._make_symbol(
                                    name=slot_name,
                                    kind="property",
                                    line_start=node.start_point[0] + 1,
                                    line_end=node.end_point[0] + 1,
                                    qualified_name=f"{parent_name}.{slot_name}",
                                    visibility=self._visibility(slot_name),
                                    parent_name=parent_name,
                                )
                            )
            return

        right = node.child_by_field_name("right")
        default_value = None
        if right:
            # Extract simple literal values
            default_value = self._extract_literal_value(right, source)

        qualified = f"{parent_name}.{name}" if parent_name else name
        vis = self._visibility(name)
        symbols.append(
            self._make_symbol(
                name=name,
                kind="property",
                line_start=node.start_point[0] + 1,
                line_end=node.end_point[0] + 1,
                qualified_name=qualified,
                visibility=vis,
                parent_name=parent_name,
                default_value=default_value,
            )
        )

    def _extract_literal_value(self, node, source) -> str | None:
        """Extract a simple literal value from a node."""
        literal_types = {
            "string",
            "integer",
            "float",
            "true",
            "false",
            "none",
            "None",
            "concatenated_string",
        }
        if node.type in literal_types:
            text = self.node_text(node, source)
            return text[:200] if len(text) <= 200 else None
        # String with string_content child
        if node.type == "string":
            for child in node.children:
                if child.type == "string_content":
                    return self.node_text(child, source)
            return self.node_text(node, source)[:200]
        # Unary minus for negative numbers
        if node.type == "unary_operator":
            op = self.node_text(node, source)
            if op.lstrip("-").strip().replace(".", "").isdigit():
                return op
        # List/tuple/dict literals — just return first ~80 chars
        if node.type in ("list", "tuple", "dictionary"):
            text = self.node_text(node, source)
            if len(text) <= 80:
                return text
        return None

    def _detect_self_name(self, func_node) -> bytes:
        """Detect the self/cls parameter name from a method's first argument (Pyan-inspired)."""
        params = func_node.child_by_field_name("parameters")
        if params:
            for child in params.children:
                if child.type == "identifier":
                    return child.text
                # typed_parameter: (self: Self) or typed_default_parameter
                if child.type in ("typed_parameter", "typed_default_parameter"):
                    name_node = child.child_by_field_name("name")
                    if name_node and name_node.type == "identifier":
                        return name_node.text
        return b"self"

    def _extract_init_attributes(self, body_node, source, symbols, parent_name, dunder_all, self_name):
        """Extract instance attributes from __init__ body (self.x = value)."""
        seen = set()
        # Collect existing class-level property names to avoid duplicates
        for sym in symbols:
            if sym.get("parent_name") == parent_name and sym.get("kind") == "property":
                seen.add(sym["name"])

        self._collect_self_assignments(body_node, source, symbols, parent_name, dunder_all, self_name, seen)

    def _collect_self_assignments(self, node, source, symbols, parent_name, dunder_all, self_name, seen):
        """Walk __init__ body collecting self.x = ... assignments."""
        for child in node.children:
            if child.type == "expression_statement":
                for sub in child.children:
                    if sub.type == "assignment":
                        self._try_extract_self_attr(
                            sub,
                            source,
                            symbols,
                            parent_name,
                            dunder_all,
                            self_name,
                            seen,
                        )
            elif child.type == "assignment":
                self._try_extract_self_attr(
                    child,
                    source,
                    symbols,
                    parent_name,
                    dunder_all,
                    self_name,
                    seen,
                )
            # Recurse into conditional/try/with blocks (common in __init__)
            elif child.type in (
                "if_statement",
                "try_statement",
                "with_statement",
                "for_statement",
                "block",
            ):
                self._collect_self_assignments(
                    child,
                    source,
                    symbols,
                    parent_name,
                    dunder_all,
                    self_name,
                    seen,
                )

    def _try_extract_self_attr(self, assign_node, source, symbols, parent_name, dunder_all, self_name, seen):
        """If assign_node is `self.x = value`, extract x as a property symbol."""
        left = assign_node.child_by_field_name("left")
        if left is None or left.type != "attribute":
            return
        obj = left.child_by_field_name("object")
        if obj is None or obj.type != "identifier" or obj.text != self_name:
            return
        attr_node = left.child_by_field_name("attribute")
        if attr_node is None:
            return
        attr_name = self.node_text(attr_node, source)
        if attr_name in seen:
            return
        seen.add(attr_name)

        right = assign_node.child_by_field_name("right")
        default_value = self._extract_literal_value(right, source) if right else None

        qualified = f"{parent_name}.{attr_name}"
        symbols.append(
            self._make_symbol(
                name=attr_name,
                kind="property",
                line_start=assign_node.start_point[0] + 1,
                line_end=assign_node.end_point[0] + 1,
                qualified_name=qualified,
                visibility=self._visibility(attr_name),
                parent_name=parent_name,
                default_value=default_value,
            )
        )

    def _is_exported(self, name: str, dunder_all: set[str] | None) -> bool:
        if dunder_all is not None:
            return name in dunder_all
        return not name.startswith("_")

    def _walk_refs(self, node, source, file_path, refs, scope_name):
        for child in node.named_children:
            kind = child.type
            if kind == "import_statement":
                self._extract_import(child, source, refs, scope_name)
            elif kind == "import_from_statement":
                self._extract_from_import(child, source, refs, scope_name)
            elif kind == "call":
                self._extract_call(child, source, refs, scope_name)
            elif kind == "decorated_definition":
                self._extract_decorator_refs(child, source, refs, scope_name)
                self._walk_refs(child, source, file_path, refs, scope_name)
            elif kind == "identifier" and node.type in (
                "return_statement",
                "yield",
                "parenthesized_expression",
                "conditional_expression",
            ):
                self._emit_bare_identifier_ref(child, source, refs, scope_name, local_only=True)
            elif kind in ("assignment", "expression_statement"):
                # Walk type annotations on assignments: x: Path = ..., self.x: int = ...
                self._extract_assignment_type_refs(child, source, refs, scope_name)
                # Type aliases:
                #   X: TypeAlias = list[Item]
                #   type X = list[Item]
                self._extract_type_alias_refs(child, source, refs, scope_name)
                if kind == "assignment":
                    left = child.child_by_field_name("left")
                    right = child.child_by_field_name("right")
                    if left is not None and self.node_text(left, source) == "__all__" and right is not None:
                        self._extract_dunder_all_refs(right, source, refs, scope_name)
                    elif right is not None and right.type == "identifier":
                        # Preserve the actual callback in `alias = callback`;
                        # later uses of the local alias must not resolve to an
                        # unrelated global symbol with the alias's name.
                        self._emit_bare_identifier_ref(right, source, refs, scope_name)
                self._walk_refs(child, source, file_path, refs, scope_name)
            elif kind == "augmented_assignment":
                # __all__ += [...] at module or class level
                aug_left = child.child_by_field_name("left")
                aug_right = child.child_by_field_name("right")
                if aug_left is not None and self.node_text(aug_left, source) == "__all__" and aug_right is not None:
                    self._extract_dunder_all_refs(aug_right, source, refs, scope_name)
                # The RHS can itself call a function, e.g. parts += convert(items).
                self._walk_refs(child, source, file_path, refs, scope_name)
            elif kind == "type_alias_statement":
                # PEP 695 type aliases: `type Alias = Expr`
                self._extract_type_alias_refs(child, source, refs, scope_name)
                self._walk_refs(child, source, file_path, refs, scope_name)
            elif kind == "with_statement":
                # Extract calls from with-statement context managers:
                # `with open_db() as conn:` → call to open_db
                self._walk_refs(child, source, file_path, refs, scope_name)
            elif kind == "raise_statement":
                # `raise ValueError(...)` → call edge to ValueError
                self._extract_raise_refs(child, source, refs, scope_name)
            elif kind == "except_clause":
                # `except ValueError as e:` → type_ref to ValueError
                self._extract_except_refs(child, source, refs, scope_name)
                self._walk_refs(child, source, file_path, refs, scope_name)
            elif kind == "class_pattern":
                # `case MyType(x=1):` in a match statement — MyType is a type
                # reference, not a call. The dotted_name holds the class name.
                self._extract_class_pattern_refs(child, source, refs, scope_name)
            elif (
                kind in ("identifier", "attribute")
                and node.type in ("argument_list", "list", "tuple", "set")
                and not self._is_class_base_list(node)
                and not self._is_except_type_tuple(node)
            ):
                # Higher-order-dispatch blind spot: a bare identifier handed
                # to a call as a positional argument (`safe("disk", probe)`)
                # or sitting inside a list/tuple/set literal
                # (`[probe_disk, probe_cpu]`) is a real reference — the
                # function is being registered for later invocation through
                # a runtime lookup the static walker can't follow otherwise.
                # Without this, every callback in a dispatch table looks
                # dead to `roam dead`. Mirrors the JS extractor's
                # `_emit_argument_identifier_ref` (Bug 2) plus the
                # container-literal case Python's registry idiom needs.
                # Class base lists (`class Foo(Base):`) are excluded — an
                # `argument_list` there already gets an `inherits` edge from
                # `_pending_inherits`; adding a `reference` edge too would
                # just double the row for no precision gain.
                # Attribute form covers Django/DRF patterns like
                # `router.register(r'users', viewsets.UserViewSet)` where
                # the view class is referenced via dotted path rather than
                # a bare name.
                if kind == "identifier":
                    self._emit_bare_identifier_ref(child, source, refs, scope_name)
                else:
                    self._emit_bare_attribute_ref(child, source, refs, scope_name)
            elif kind == "keyword_argument":
                # `safe(name="disk", fn=probe_disk)` — same higher-order
                # reference as a positional argument, just named.
                self._extract_keyword_argument_ref(child, source, refs, scope_name)
            elif kind == "pair" and node.type == "dictionary":
                # `{"disk": probe_disk}` — a dict-literal registry entry.
                # The concrete defect this closes: `handlers = {"a":
                # probe_disk}` left every `probe_*` handler unreferenced.
                self._extract_pair_value_ref(child, source, refs, scope_name)
            elif child.child_count:
                # No references can occur below a leaf.
                # Recurse, updating scope for classes/functions
                new_scope = scope_name
                if kind in ("function_definition", "class_definition"):
                    n = child.child_by_field_name("name")
                    if n:
                        fname = self.node_text(n, source)
                        new_scope = f"{scope_name}.{fname}" if scope_name else fname
                    # Extract type annotation refs from function parameters and return
                    if kind == "function_definition":
                        self._extract_type_refs(child, source, refs, new_scope)
                    # PEP 695 type parameter bounds: def f[T: MyBound](...) / class C[T: B]:
                    self._extract_type_parameter_refs(child, source, refs, new_scope)
                    # Generic base type args: class C(Generic[MyItem]) — walk subscript args
                    if kind == "class_definition":
                        self._extract_class_base_type_args(child, source, refs, new_scope)
                        if self._enclosing_function(child) is None:
                            self._extract_class_base_identifier_type_refs(child, source, refs, new_scope)
                if kind == "function_definition" and self._enclosing_function(child) is not None:
                    body = child.child_by_field_name("body")
                    # Defaults run while the enclosing function defines this local.
                    params = child.child_by_field_name("parameters")
                    if params is not None:
                        self._walk_refs(params, source, file_path, refs, scope_name)
                    if body is not None:
                        self._walk_refs(body, source, file_path, refs, new_scope)
                else:
                    self._walk_refs(child, source, file_path, refs, new_scope)

    @staticmethod
    def _enclosing_function(node):
        parent = node.parent
        while parent is not None:
            if parent.type == "function_definition":
                return parent
            if parent.type == "class_definition":
                break
            parent = parent.parent
        return None

    def _extract_decorator_refs(self, decorated_node, source, refs, scope_name):
        """Extract references from decorators (e.g., @cache, @app.route)."""
        definition = decorated_node.child_by_field_name("definition")
        if (
            definition is not None
            and definition.type == "function_definition"
            and self._enclosing_function(definition) is not None
        ):
            name = definition.child_by_field_name("name")
            if name is not None:
                # Applying a decorator passes the function object to it.
                ref = self._make_reference(
                    target_name=self.node_text(name, source),
                    kind="reference",
                    line=decorated_node.start_point[0] + 1,
                    source_name=scope_name,
                )
                ref["local_target_line"] = ref["line"]
                refs.append(ref)
        for child in decorated_node.children:
            if child.type == "decorator":
                # The decorator content is after the '@'
                for sub in child.children:
                    if sub.type == "identifier":
                        name = self.node_text(sub, source)
                        ref = self._make_reference(
                            target_name=name,
                            kind="call",
                            line=sub.start_point[0] + 1,
                            source_name=scope_name,
                        )
                        if self._bind_identifier(sub, source, ref):
                            refs.append(ref)
                    elif sub.type == "attribute":
                        name = self.node_text(sub, source)
                        refs.append(
                            self._make_reference(
                                target_name=name,
                                kind="call",
                                line=sub.start_point[0] + 1,
                                source_name=scope_name,
                            )
                        )
                    elif sub.type == "call":
                        self._extract_call(sub, source, refs, scope_name)

    def _extract_raise_refs(self, raise_node, source, refs, scope_name):
        """Extract references from raise statements: raise ValueError(...)."""
        for child in raise_node.children:
            if child.type == "call":
                self._extract_call(child, source, refs, scope_name)
            elif child.type == "identifier":
                # An exception class can be raised without parentheses. A
                # caught value or parameter in `raise err` or `from err`
                # does not instantiate a matching project symbol.
                name = self.node_text(child, source)
                if self._is_locally_bound(child, source, name):
                    continue
                refs.append(
                    self._make_reference(
                        target_name=name,
                        kind="call",
                        line=child.start_point[0] + 1,
                        source_name=scope_name,
                    )
                )

    def _except_types_from_node(self, node, source, refs, scope_name):
        """Extract exception type references from a single AST node."""
        if node.type == "identifier":
            name = self.node_text(node, source)
            if name not in _BUILTIN_TYPES:
                refs.append(
                    self._make_reference(
                        target_name=name,
                        kind="type_ref",
                        line=node.start_point[0] + 1,
                        source_name=scope_name,
                    )
                )
        elif node.type == "tuple":
            for sub in node.children:
                if sub.type == "identifier":
                    name = self.node_text(sub, source)
                    if name not in _BUILTIN_TYPES:
                        refs.append(
                            self._make_reference(
                                target_name=name,
                                kind="type_ref",
                                line=sub.start_point[0] + 1,
                                source_name=scope_name,
                            )
                        )
        elif node.type == "attribute":
            name = self.node_text(node, source)
            refs.append(
                self._make_reference(
                    target_name=name,
                    kind="type_ref",
                    line=node.start_point[0] + 1,
                    source_name=scope_name,
                )
            )

    def _extract_except_refs(self, except_node, source, refs, scope_name):
        """Extract type references from except clauses: except ValueError as e."""
        for child in except_node.children:
            if child.type == "identifier":
                name = self.node_text(child, source)
                if name not in _BUILTIN_TYPES and name not in ("except", "as"):
                    refs.append(
                        self._make_reference(
                            target_name=name,
                            kind="type_ref",
                            line=child.start_point[0] + 1,
                            source_name=scope_name,
                        )
                    )
                    return
            elif child.type == "as_pattern":
                for sub in child.children:
                    if sub.type in ("identifier", "tuple", "attribute"):
                        self._except_types_from_node(sub, source, refs, scope_name)
                        return
            elif child.type in ("tuple", "attribute"):
                self._except_types_from_node(child, source, refs, scope_name)
                return

    def _extract_class_pattern_refs(self, class_pattern_node, source, refs, scope_name):
        """Emit a type_ref for the class name in a match-case class pattern.

        ``case MyType(x=1):`` — the ``dotted_name`` child of ``class_pattern``
        names the matched type; sub-patterns may themselves be class patterns
        and are recursed into so nested patterns are also captured.
        """
        for child in class_pattern_node.children:
            if child.type == "dotted_name":
                name = self.node_text(child, source)
                if name not in _BUILTIN_TYPES:
                    refs.append(
                        self._make_reference(
                            target_name=name,
                            kind="type_ref",
                            line=child.start_point[0] + 1,
                            source_name=scope_name,
                        )
                    )
            elif child.type == "class_pattern":
                # Nested class pattern inside keyword/positional patterns
                self._extract_class_pattern_refs(child, source, refs, scope_name)

    def _extract_type_parameter_refs(self, def_node, source, refs, scope_name):
        """Walk PEP 695 type parameter bounds: ``def f[T: MyBound]`` or ``class C[T: B]``.

        The ``type_parameter`` child of a function or class definition holds
        ``constrained_type`` nodes whose second ``type`` child is the bound.
        Without this, ``MyBound`` in ``[T: MyBound]`` is silently skipped.
        """
        for child in def_node.children:
            if child.type != "type_parameter":
                continue
            for param in child.children:
                if param.type != "type":
                    continue
                # The param's child may be a constrained_type (T: Bound)
                for sub in param.children:
                    if sub.type == "constrained_type":
                        # constrained_type: [type(name), :, type(bound)]
                        type_children = [c for c in sub.children if c.type == "type"]
                        # Bound is the last type child (after the colon)
                        if len(type_children) >= 2:
                            self._walk_type_node(type_children[-1], source, refs, scope_name)

    def _extract_class_base_type_args(self, class_node, source, refs, scope_name):
        """Walk subscript type arguments in class base-class list.

        ``class C(Generic[MyItem]):`` — the ``argument_list`` of a
        ``class_definition`` uses ``subscript`` nodes for generic bases.
        The subscript arguments (e.g. ``MyItem``) are type references but
        are not visited by the identifier branch (which skips the base list
        to avoid duplicating the ``inherits`` edge).
        """
        bases = class_node.child_by_field_name("superclasses")
        if bases is None:
            # Tree-sitter-python uses argument_list for base classes
            for child in class_node.children:
                if child.type == "argument_list":
                    bases = child
                    break
        if bases is None:
            return
        for base in bases.children:
            if base.type == "subscript":
                # subscript: identifier [ type_args ]
                # Walk the slice/index part as a type context
                for sub in base.children:
                    if sub.type not in ("[", "]") and sub != base.children[0]:
                        self._walk_type_node(sub, source, refs, scope_name)

    def _extract_type_refs(self, func_node, source, refs, scope_name):
        """Extract references from type annotations in function signatures."""
        # Parameter type annotations
        params = func_node.child_by_field_name("parameters")
        if params:
            for param in params.children:
                type_node = param.child_by_field_name("type")
                if type_node:
                    self._walk_type_node(type_node, source, refs, scope_name)

        # Return type annotation
        ret = func_node.child_by_field_name("return_type")
        if ret:
            self._walk_type_node(ret, source, refs, scope_name)

    def _extract_assignment_type_refs(self, node, source, refs, scope_name):
        """Extract type_ref edges from annotated assignments (class fields, module vars)."""
        targets = [node] if node.type == "assignment" else []
        if node.type == "expression_statement":
            for sub in node.children:
                if sub.type == "assignment":
                    targets.append(sub)
        for assign in targets:
            type_node = assign.child_by_field_name("type")
            if type_node:
                self._walk_type_node(type_node, source, refs, scope_name)

    def _extract_type_alias_refs(self, node, source, refs, scope_name):
        """Extract type_ref edges from type alias declarations."""
        if node.type == "expression_statement":
            for sub in node.children:
                if sub.type in ("assignment", "type_alias_statement"):
                    self._extract_type_alias_refs(sub, source, refs, scope_name)
            return

        if node.type == "type_alias_statement":
            rhs = node.child_by_field_name("right")
            if rhs is None:
                # Fallback for parser variants without field names
                type_children = [c for c in node.children if c.type == "type"]
                rhs = type_children[-1] if len(type_children) >= 2 else None
            if rhs is not None:
                self._walk_type_node(rhs, source, refs, scope_name)
            return

        if node.type != "assignment":
            return

        type_node = node.child_by_field_name("type")
        if type_node is None or not self._is_type_alias_annotation(type_node, source):
            return

        rhs = node.child_by_field_name("right")
        if rhs is not None:
            self._walk_type_node(rhs, source, refs, scope_name)

    def _is_type_alias_annotation(self, node, source) -> bool:
        text = self.node_text(node, source).strip()
        return text == "TypeAlias" or text.endswith(".TypeAlias")

    def _walk_type_node(self, node, source, refs, scope_name):
        """Walk a type annotation node and extract type references."""
        if node.type == "identifier":
            name = self.node_text(node, source)
            if name not in _BUILTIN_TYPES:
                refs.append(
                    self._make_reference(
                        target_name=name,
                        kind="type_ref",
                        line=node.start_point[0] + 1,
                        source_name=scope_name,
                    )
                )
        elif node.type == "attribute":
            name = self.node_text(node, source)
            refs.append(
                self._make_reference(
                    target_name=name,
                    kind="type_ref",
                    line=node.start_point[0] + 1,
                    source_name=scope_name,
                )
            )
        elif node.type == "string":
            # Forward reference: Optional["Config"] -> extract "Config"
            for child in node.children:
                if child.type == "string_content":
                    name = self.node_text(child, source).strip()
                    # Simple identifier forward ref: "Config"
                    if name.isidentifier() and name not in _BUILTIN_TYPES:
                        refs.append(
                            self._make_reference(
                                target_name=name,
                                kind="type_ref",
                                line=child.start_point[0] + 1,
                                source_name=scope_name,
                            )
                        )
                    # Dotted forward ref: "module.ClassName"
                    elif "." in name and all(p.isidentifier() for p in name.split(".")):
                        refs.append(
                            self._make_reference(
                                target_name=name,
                                kind="type_ref",
                                line=child.start_point[0] + 1,
                                source_name=scope_name,
                            )
                        )
        elif node.type == "generic_type":
            # A subscripted generic: List[Item], Optional["Fwd"], Literal["x"].
            # First child is the base (identifier/attribute); the rest is the
            # `type_parameter` bracket. For PEP 586 ``Literal[...]`` the bracket
            # holds VALUES, not type names — recursing into it via the ``string``
            # branch above mints phantom forward-reference ``type_ref`` edges for
            # any arg that happens to be a valid identifier (e.g. the ``"symbol"``
            # in ``Literal["symbol", "file", ...]`` binds to a real ``symbol``
            # symbol, closing a false import cycle). Walk only the base so
            # ``Literal`` itself still resolves, then stop. This conserves both
            # forward-reference recall (Optional["Fwd"] still resolves) and
            # Literal-value precision (Literal args no longer leak as types).
            base = node.children[0] if node.children else None
            base_name = self.node_text(base, source).rsplit(".", 1)[-1] if base is not None else ""
            if base_name == "Literal":
                if base is not None:
                    self._walk_type_node(base, source, refs, scope_name)
                return
            if base_name == "Annotated":
                # PEP 593: Annotated[type, *metadata].  Only the first argument
                # is the type; remaining arguments are runtime metadata (e.g.
                # Field(...), validators, constraints) — NOT type references.
                # Walk the base (``Annotated`` itself) and only the first arg
                # inside the ``type_parameter`` bracket.
                if base is not None:
                    self._walk_type_node(base, source, refs, scope_name)
                for child in node.children:
                    if child.type == "type_parameter":
                        for sub in child.children:
                            if sub.type in ("[", "]", ","):
                                continue
                            self._walk_type_node(sub, source, refs, scope_name)
                            break  # only the first arg
                return
            for child in node.children:
                self._walk_type_node(child, source, refs, scope_name)
        else:
            # Recurse into other composite type nodes (union_type, tuple, etc.)
            for child in node.children:
                self._walk_type_node(child, source, refs, scope_name)

    def _extract_import(self, node, source, refs, scope_name):
        # import x, import x.y, import x as y
        for child in node.children:
            if child.type == "dotted_name":
                mod = self.node_text(child, source)
                refs.append(
                    self._make_reference(
                        target_name=mod,
                        kind="import",
                        line=child.start_point[0] + 1,
                        source_name=scope_name,
                        import_path=mod,
                    )
                )
            elif child.type == "aliased_import":
                name_node = child.child_by_field_name("name")
                if name_node:
                    mod = self.node_text(name_node, source)
                    refs.append(
                        self._make_reference(
                            target_name=mod,
                            kind="import",
                            line=child.start_point[0] + 1,
                            source_name=scope_name,
                            import_path=mod,
                        )
                    )

    def _extract_from_import(self, node, source, refs, scope_name):
        # from x import y, z
        module_node = node.child_by_field_name("module_name")
        mod_path = self.node_text(module_node, source) if module_node else ""

        for child in node.children:
            if child == module_node or child.type not in ("dotted_name", "aliased_import", "wildcard_import"):
                continue
            original = child.child_by_field_name("name") if child.type == "aliased_import" else child
            if original is None:
                continue
            name = self.node_text(original, source)
            ref = self._make_reference(
                target_name=name,
                kind="import",
                line=child.start_point[0] + 1,
                source_name=scope_name,
                import_path=f"{mod_path}.{name}" if mod_path else name,
            )
            if scope_name and mod_path and name != "*":
                # Import edges inside methods have an owning symbol too.
                ref["python_import_module"] = mod_path
            refs.append(ref)

    def _extract_typevar_refs(self, args_node, source, refs, scope_name) -> None:
        """Emit type_ref edges for TypeVar constraint and bound arguments.

        Handles two patterns:
          TypeVar("T", bound=MyBase)           → type_ref to MyBase
          TypeVar("T", MyType, OtherType)      → type_ref to MyType, OtherType

        The first positional argument is the string name ("T") and is skipped.
        Subsequent positional identifier arguments are constraint types.
        A keyword_argument with key "bound" whose value is an identifier is the
        upper-bound type.
        """
        positional_count = 0
        for child in args_node.children:
            if child.type in (",", "(", ")"):
                continue
            if child.type == "string":
                # The TypeVar name string — skip it
                positional_count += 1
                continue
            if child.type == "identifier":
                # Positional constraint: TypeVar("T", MyType, OtherType)
                positional_count += 1
                if positional_count > 1:
                    name = self.node_text(child, source)
                    if name and name not in _BUILTIN_TYPES:
                        refs.append(
                            self._make_reference(
                                target_name=name,
                                kind="type_ref",
                                line=child.start_point[0] + 1,
                                source_name=scope_name,
                            )
                        )
            elif child.type == "keyword_argument":
                # bound=MyBase or constraints=[...] keyword form
                key_node = child.child_by_field_name("name")
                val_node = child.child_by_field_name("value")
                if key_node and val_node and self.node_text(key_node, source) == "bound":
                    if val_node.type == "identifier":
                        name = self.node_text(val_node, source)
                        if name and name not in _BUILTIN_TYPES:
                            refs.append(
                                self._make_reference(
                                    target_name=name,
                                    kind="type_ref",
                                    line=val_node.start_point[0] + 1,
                                    source_name=scope_name,
                                )
                            )

    def _bind_identifier(self, node, source, ref, *, local_only=False, receiver=False):
        """Keep local identity first and never resolve an alias by its spelling alone."""
        name = ref["target_name"]
        parent = node.parent
        while local_only and parent is not None and parent.type == "parenthesized_expression":
            parent = parent.parent
        returned = local_only and parent is not None and parent.type in ("return_statement", "yield")
        # Import resolution, nested definition lookup and shadowing need
        # the same lexical ancestors. Reuse them only for this occurrence.
        scopes = tuple(self._containing_value_scopes(node, include_bindings=True))
        if not local_only or returned:
            scope = next((s for s in scopes if s.type in ("function_definition", "lambda")), None)
            imported = self._method_targets.function_import(scope, node)
            if imported is not None:
                if not imported or self._is_locally_bound(node, source, name, scopes=scopes, stop_at=scope):
                    return False
                ref["python_import_module"], ref["target_name"] = imported
                return True
        target_line = self._local_function_line(node, source, name, scopes)
        if target_line is not None:
            ref["local_target_line"] = target_line
            return True
        if local_only:
            # Returning a function passes its identity to the caller. A
            # plain data return must not search the repository by spelling.
            if not returned or self._is_locally_bound(node, source, name, scopes=scopes):
                return False
            if self._method_targets.module_function(node):
                ref["python_import_module"] = ""
                return True
            imported = self._method_targets.from_imports.get(node.text)
            if not imported or self._method_targets.competing_binding(node):
                return False
            ref["python_import_module"], ref["target_name"] = imported
            return True
        binding = self._method_targets.from_imports.get(node.text)
        renamed = binding is not None and binding[1] != name
        # A call through an injected parameter or other local value does
        # not establish a dependency on an unrelated global function.
        if self._is_locally_bound(node, source, name, scopes=scopes):
            return False
        # A plain function import carries the same module identity as an
        # alias. Without it, two modules exporting e.g. loc() can acquire
        # each other's callers and callbacks just by their index order.
        plain_function = binding is not None and not renamed and not name[:1].isupper()
        if ref["kind"] == "reference" and not renamed:
            if name in _BUILTIN_TYPES:
                return False
            if binding is None:
                return True
            # References to constants need the import identity too. An
            # identically named option in another module is unrelated.
            if self._method_targets.competing_binding(node):
                return False
            ref["python_import_module"], ref["target_name"] = binding
            return True
        if not receiver and binding is None:
            return True
        # A plain constructor import is only a disambiguation hint. A
        # repeated local import can name the very same class (e.g. pytest's
        # Parser). Preserve normal lookup if the hint cannot be established.
        # An alias, in contrast, must never fall back to its local spelling.
        if self._method_targets.competing_binding(node):
            return not (renamed or receiver or plain_function)
        if renamed or receiver or plain_function:
            # Empty module selects this file's exports. A call recovered from
            # a receiver must never fall back to a global name match.
            ref["python_import_module"], ref["target_name"] = binding or ("", name)
        else:
            # Prefer the declared class over the generic uppercase-name heuristic.
            ref["python_constructor_module"] = binding[0]
        return True

    def _extract_receiver_calls(self, node, source, refs, scope_name):
        """Walk the receiver and its evaluated operands in build()[key()].read().

        Calls own their arguments. Visit each remaining operand once, keeping
        receiver binding rules even for an index, a slice or a literal value.
        Keep the ordinary walk for a selected callable such as (f or
        (lambda x: parse(x)))(text), but do not infer calls to lambdas stored
        in a container.
        """
        pending = [(node, False)]
        while pending:
            node, operand = pending.pop()
            if node is None:
                continue
            if node.type == "attribute":
                pending.append((node.child_by_field_name("object"), operand))
            elif node.type == "call":
                self._extract_call(node, source, refs, scope_name, receiver=True)
                pending.append((node.child_by_field_name("function"), operand))
            elif node.type in ("parenthesized_expression", "await"):
                pending.extend((child, operand) for child in reversed(node.named_children))
            elif node.type == "subscript":
                value = node.child_by_field_name("value")
                pending.extend((child, operand or child != value) for child in reversed(node.named_children))
            elif not operand and node.type in ("boolean_operator", "conditional_expression"):
                self._walk_refs(node, source, "", refs, scope_name)
            elif node.type in (
                "slice",
                "boolean_operator",
                "conditional_expression",
                "binary_operator",
                "dictionary",
                "pair",
                "list",
                "tuple",
                "set",
            ):
                pending.extend((child, True) for child in reversed(node.named_children))

    def _module_member(self, node, source):
        root = node.child_by_field_name("object")
        if root is None or root.type != "identifier" or node.child_by_field_name("attribute") is None:
            return None
        scope = next(self._containing_value_scopes(root), None)
        binding = self._method_targets.module_member(node, scope)
        if binding is None:
            binding = self._method_targets.exported_member(node, scope)
        if binding is None and scope is not None:
            lazy = self._method_targets.lazy_module_member(node, scope, self._comprehension_binds, source)
            if lazy is not None:
                return lazy
            scope = None
            binding = self._method_targets.module_member(node)
            if binding is None:
                binding = self._method_targets.exported_member(node)
        if binding and self._is_locally_bound(root, source, self.node_text(root, source), stop_at=scope):
            return ()
        return binding

    def _extract_call(self, node, source, refs, scope_name, *, receiver=False):
        func_node = node.child_by_field_name("function")
        if func_node is None:
            return

        target_line = (
            self._method_targets.target(func_node, self._comprehension_binds, source)
            if func_node.type == "attribute"
            else None
        )
        module_member = (
            self._module_member(func_node, source) if func_node.type == "attribute" and target_line is None else None
        )
        if receiver and func_node.type != "identifier" and target_line is None and module_member is None:
            # Unknown receiver identity does not obscure explicit calls in its arguments.
            args = node.child_by_field_name("arguments")
            if args is not None:
                self._walk_refs(args, source, "", refs, scope_name)
            return
        name = self.node_text(func_node, source)
        if not receiver and "(" in name:
            self._extract_receiver_calls(func_node, source, refs, scope_name)
        ref = self._make_reference(
            target_name=name,
            kind="call",
            line=func_node.start_point[0] + 1,
            source_name=scope_name,
        )
        emit_call = True
        if func_node.type == "identifier":
            emit_call = self._bind_identifier(func_node, source, ref, receiver=receiver)
        elif target_line is not None:
            ref["target_name"] = self.node_text(func_node.child_by_field_name("attribute"), source)
            ref["local_target_line"] = target_line
        elif module_member is not None:
            emit_call = bool(module_member)
            if emit_call:
                ref["python_import_module"], ref["target_name"] = module_member
        if emit_call:
            refs.append(ref)

        # Recurse into call arguments for nested calls
        args = node.child_by_field_name("arguments")
        if args:
            # TypeVar("T", bound=MyBase) and TypeVar("T", MyType, OtherType):
            # constraint/bound arguments are type references, not value references.
            if name == "TypeVar":
                self._extract_typevar_refs(args, source, refs, scope_name)
            bare = name.rsplit(".", 1)[-1]
            if bare == "cast":
                self._extract_cast_type_ref(args, source, refs, scope_name)
            elif bare in ("isinstance", "issubclass"):
                self._extract_isinstance_type_refs(args, source, refs, scope_name)
            self._walk_refs(args, source, "", refs, scope_name)

    def _extract_cast_type_ref(self, args_node, source, refs, scope_name) -> None:
        """Emit a type_ref for the first argument of cast(Type, value)."""
        positional = [c for c in args_node.children if c.type not in (",", "(", ")")]
        if positional:
            self._walk_type_node(positional[0], source, refs, scope_name)

    def _extract_isinstance_type_refs(self, args_node, source, refs, scope_name) -> None:
        """Emit type_ref(s) for the type argument of isinstance/issubclass."""
        positional = [c for c in args_node.children if c.type not in (",", "(", ")")]
        if len(positional) < 2:
            return
        type_arg = positional[1]
        if type_arg.type in ("identifier", "attribute"):
            self._walk_type_node(type_arg, source, refs, scope_name)
        elif type_arg.type == "tuple":
            for sub in type_arg.children:
                if sub.type in ("identifier", "attribute"):
                    self._walk_type_node(sub, source, refs, scope_name)

    def _extract_dunder_all_refs(self, list_node, source, refs, scope_name) -> None:
        """Emit export refs for names declared in __all__ = [...] or __all__ += [...]."""
        items = list_node.children if list_node.type == "list" else [list_node]
        for child in items:
            if child.type == "string":
                content = self._extract_string_content(child, source)
                if content and content.isidentifier():
                    refs.append(
                        self._make_reference(
                            target_name=content,
                            kind="export",
                            line=child.start_point[0] + 1,
                            source_name=scope_name,
                        )
                    )

    def _extract_class_base_identifier_type_refs(self, class_node, source, refs, scope_name) -> None:
        """Emit type_ref edges for plain identifier/attribute base classes."""
        bases = class_node.child_by_field_name("superclasses")
        if bases is None:
            for child in class_node.children:
                if child.type == "argument_list":
                    bases = child
                    break
        if bases is None:
            return
        for base in bases.children:
            if base.type == "identifier":
                name = self.node_text(base, source)
                if name and name not in _BUILTIN_TYPES:
                    refs.append(
                        self._make_reference(
                            target_name=name,
                            kind="type_ref",
                            line=base.start_point[0] + 1,
                            source_name=scope_name,
                        )
                    )
            elif base.type == "attribute":
                name = self.node_text(base, source)
                if name:
                    refs.append(
                        self._make_reference(
                            target_name=name,
                            kind="type_ref",
                            line=base.start_point[0] + 1,
                            source_name=scope_name,
                        )
                    )

    @staticmethod
    def _is_except_type_tuple(node) -> bool:
        """The types in `except (A, B) as err` already have type_ref edges."""
        if node.type != "tuple":
            return False
        parent = node.parent
        if parent is not None and parent.type == "as_pattern":
            parent = parent.parent
        return parent is not None and parent.type == "except_clause"

    @staticmethod
    def _is_class_base_list(node) -> bool:
        """True when ``node`` is the ``argument_list`` of a class's base-class
        list (``class Foo(Base):``) rather than a call's arguments. Tree-
        sitter-python reuses the ``argument_list`` node type for both."""
        parent = node.parent
        return node.type == "argument_list" and parent is not None and parent.type == "class_definition"

    def _emit_bare_identifier_ref(self, node, source, refs, scope_name, *, local_only=False) -> None:
        """Record a bare identifier used in VALUE position as a reference.

        Covers the higher-order-dispatch blind spot: a function/class name
        that is handed to something else by name — as a call argument
        (``safe("disk", probe_disk)``) or as an element of a list/tuple/set
        literal (``[probe_disk, probe_cpu]``) — rather than called or
        assigned directly. Builtin type names (``list``, ``dict``, ...) are
        skipped since they never resolve to an indexed symbol and would
        only add noise.
        """
        name = self.node_text(node, source)
        if not name:
            return
        ref = self._make_reference(
            target_name=name,
            kind="reference",
            line=node.start_point[0] + 1,
            source_name=scope_name,
        )
        if self._bind_identifier(node, source, ref, local_only=local_only):
            refs.append(ref)

    def _local_function_line(self, node, source, name: str, ancestors) -> int | None:
        """Look up a written local definition through the containing Python scopes."""
        scopes = []
        for scope in ancestors:
            if scope.type == "as_pattern_target":
                if self.node_text(scope, source) == name:
                    return None
                continue
            scopes.append(scope)
            if scope.type in _COMPREHENSION_NODES:
                continue
            if scope.id not in self._local_functions:
                definitions = {}
                body = scope.child_by_field_name("body")
                if scope.type == "function_definition":
                    for definition, wrapper in nested_function_definitions(body, include_classes=True):
                        name_node = definition.child_by_field_name("name")
                        if name_node is not None:
                            definitions.setdefault(self.node_text(name_node, source), []).append((definition, wrapper))
                self._local_functions[scope.id] = definitions
            definitions = self._local_functions[scope.id].get(name)
            if not definitions:
                continue
            for inner in scopes:
                if inner.type in _COMPREHENSION_NODES:
                    if self._comprehension_binds(inner, node, source, name):
                        return None
                else:
                    bound, globals_, _ = self._function_bindings(inner, source)
                    if name in globals_ or (inner != scope and name in bound):
                        return None
            # A closure can use a sibling defined later. A use in a declaration's
            # header still sees the previous binding, while a recursive use in its
            # body belongs to the current definition.
            _, target = definitions[0]
            for definition, wrapper in reversed(definitions):
                body = definition.child_by_field_name("body")
                if wrapper.end_byte <= node.start_byte or (
                    body is not None and body.start_byte <= node.start_byte < body.end_byte
                ):
                    target = wrapper
                    break
            _, _, writes = self._function_bindings(scope, source)
            if any(target.end_byte < write < node.start_byte for write in writes.get(name, ())):
                return None
            return target.start_point[0] + 1
        return None

    def _comprehension_binds(self, comprehension, node, source, name):
        clauses = [child for child in comprehension.named_children if child.type == "for_in_clause"]
        if not clauses:
            return False
        # The first iterable runs before the comprehension binds loop variables.
        iterable = clauses[0].child_by_field_name("right")
        if iterable is not None and iterable.start_byte <= node.start_byte < iterable.end_byte:
            return False
        return any(name in self._binding_target_names(clause.child_by_field_name("left"), source) for clause in clauses)

    @staticmethod
    def _containing_value_scopes(node, *, include_bindings=False):
        current = node.parent
        while current is not None:
            if current.type in ("function_definition", "lambda"):
                body = current.child_by_field_name("body")
                if body is not None and body.start_byte <= node.start_byte < body.end_byte:
                    yield current
            elif include_bindings and current.type in _COMPREHENSION_NODES:
                yield current
            elif include_bindings and current.type == "except_clause":
                # Both except and except* bind their alias after evaluating
                # the type expression. This also applies at module scope.
                value = current.child_by_field_name("value")
                alias = value.child_by_field_name("alias") if value is not None else None
                if alias is not None and node.start_byte >= alias.end_byte:
                    yield alias
            current = current.parent

    def _binding_target_names(self, node, source) -> set[str]:
        """Read binding patterns, excluding attribute/subscript mutation."""
        if node is None:
            return set()
        if node.type == "identifier":
            return {self.node_text(node, source)}
        patterns = {
            "pattern_list",
            "as_pattern_target",
            "tuple_pattern",
            "list_pattern",
            "tuple",
            "list",
            "list_splat_pattern",
            "dictionary_splat_pattern",
        }
        if node.type not in patterns:
            return set()
        return set().union(*(self._binding_target_names(child, source) for child in node.named_children))

    def _function_bindings(self, node, source) -> tuple[set[str], set[str], dict[str, list[int]]]:
        """Cache parameters and assignment bindings for one function body.

        Assignments bind throughout a function, including before the statement
        executes. Nested scopes do not donate their assignments to this scope.
        This is a narrow bare-value guard, not general alias/dataflow analysis.
        """
        cache = self._reference_bindings
        if node.id in cache:
            return cache[node.id]
        bound, globals_, nonlocals = set(), set(), set()
        writes: dict[str, list[int]] = {}
        params = node.child_by_field_name("parameters")
        for param in params.named_children if params is not None else ():
            name_node = param.child_by_field_name("name")
            if name_node is None:
                name_node = param.named_children[0] if param.type == "typed_parameter" else param
            bound.update(self._binding_target_names(name_node, source))
        body = node.child_by_field_name("body")
        pending = list(body.named_children) if body is not None else []
        nested_scopes = {
            "function_definition",
            "class_definition",
            "lambda",
            "decorated_definition",
        }
        while pending:
            child = pending.pop()
            if child.type in nested_scopes:
                continue
            # A walrus inside a comprehension writes to the enclosing
            # scope. for_in_clause targets stay local to the comprehension.
            if child.type == "named_expression":
                bound.update(self._binding_target_names(child.child_by_field_name("name"), source))
            elif child.type == "as_pattern" and child.parent.type == "with_item":
                bound.update(self._binding_target_names(child.child_by_field_name("alias"), source))
            elif child.type in ("assignment", "augmented_assignment"):
                names = self._binding_target_names(child.child_by_field_name("left"), source)
                bound.update(names)
                statement = child.parent
                if (
                    statement is not None
                    and (statement == body or statement.parent == body)
                    and child.child_by_field_name("right")
                ):
                    # The write happens after the RHS, which can still use the
                    # old callback (e.g. callback = register(callback)).
                    for name in names:
                        writes.setdefault(name, []).append(child.end_byte)
            elif child.type == "for_statement":
                bound.update(self._binding_target_names(child.child_by_field_name("left"), source))
            elif child.type == "global_statement":
                globals_.update(self.node_text(item, source) for item in child.named_children)
            elif child.type == "nonlocal_statement":
                nonlocals.update(self.node_text(item, source) for item in child.named_children)
            pending.extend(child.named_children)
        result = (bound - globals_ - nonlocals, globals_, writes)
        cache[node.id] = result
        return result

    def _is_locally_bound(self, node, source, name: str, *, stop_at=None, scopes=None) -> bool:
        """Resolve bare-value shadowing without inventing global-name edges."""
        if scopes is None:
            scopes = self._containing_value_scopes(node, include_bindings=True)
        for scope in scopes:
            if scope.type == "as_pattern_target":
                if self.node_text(scope, source) == name:
                    return True
                continue
            if scope.type in _COMPREHENSION_NODES:
                if self._comprehension_binds(scope, node, source, name):
                    return True
                continue
            bound, globals_, _ = self._function_bindings(scope, source)
            if name in globals_:
                return False
            if name in bound:
                return True
            if scope == stop_at:
                # This function imported the name. An outer parameter cannot
                # shadow it, but a comprehension inside the function can.
                return False
        return False

    def _emit_bare_attribute_ref(self, node, source, refs, scope_name) -> None:
        """Record a dotted attribute used in VALUE position as a reference.

        Covers Django/DRF patterns like `router.register(r'users',
        viewsets.UserViewSet)` where the class is referenced via a
        dotted module path rather than a bare name.  `self.x` and
        `cls.x` are skipped — those are instance/class attribute
        accesses, not inter-module symbol references.
        """
        obj = node.child_by_field_name("object")
        if obj is not None and obj.type == "identifier":
            obj_name = self.node_text(obj, source)
            if obj_name in ("self", "cls"):
                return
        name = self.node_text(node, source)
        if not name:
            return
        if "(" in name:
            # A value like verify().ok has an actual producer, not a dotted callback name.
            self._extract_receiver_calls(node, source, refs, scope_name)
            return
        binding = self._module_member(node, source)
        if binding == ():
            return
        ref = self._make_reference(
            target_name=name,
            kind="reference",
            line=node.start_point[0] + 1,
            source_name=scope_name,
        )
        if binding:
            ref["python_import_module"], ref["target_name"] = binding
        refs.append(ref)

    def _extract_keyword_argument_ref(self, node, source, refs, scope_name):
        """``fn=probe_disk`` in a call: the VALUE is a higher-order
        reference (see ``_emit_bare_identifier_ref``); the parameter NAME
        (``fn``) is a label, not a symbol lookup, and is skipped. Nested
        expressions on the value side (calls, containers) still need the
        normal walk, so a non-identifier value falls through to it.
        """
        value = node.child_by_field_name("value")
        if value is None:
            return
        if value.type == "identifier":
            self._emit_bare_identifier_ref(value, source, refs, scope_name)
        elif value.type == "attribute":
            self._emit_bare_attribute_ref(value, source, refs, scope_name)
        else:
            self._walk_refs(node, source, "", refs, scope_name)

    def _extract_pair_value_ref(self, node, source, refs, scope_name):
        """``"disk": probe_disk`` in a dict literal — the VALUE is a
        dispatch-table registration (see ``_emit_bare_identifier_ref``).
        Nested values (nested dict/list/call) fall through to the normal
        walk so they still resolve through their own specific handling.
        """
        value = node.child_by_field_name("value")
        if value is None:
            return
        if value.type == "identifier":
            self._emit_bare_identifier_ref(value, source, refs, scope_name)
        elif value.type == "attribute":
            self._emit_bare_attribute_ref(value, source, refs, scope_name)
        else:
            self._walk_refs(node, source, "", refs, scope_name)
