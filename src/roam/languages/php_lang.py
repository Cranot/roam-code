from __future__ import annotations

from dataclasses import dataclass, field, replace

from .base import LanguageExtractor


@dataclass(slots=True)
class _ReferenceState:
    """Class aliases belong to one namespace section of one parse."""

    rows: list[dict] = field(default_factory=list)
    namespace: str = ""
    aliases: dict[str, str] = field(default_factory=dict)
    imports_app: bool = False
    defines_app: bool = False
    methods: dict[str, str] = field(default_factory=dict)
    property_types: dict[str, str | None] = field(default_factory=dict)
    has_this: bool = False

    def class_path(self, name: str) -> str:
        if name.startswith("\\"):
            return name[1:]
        first, separator, suffix = name.partition("\\")
        if first.lower() == "namespace" and separator:
            name = suffix
        elif first.lower() in self.aliases:
            return self.aliases[first.lower()] + separator + suffix
        return f"{self.namespace}\\{name}" if self.namespace else name


class PhpExtractor(LanguageExtractor):
    """PHP symbol and reference extractor.

    Handles namespaces, use statements, classes, interfaces, traits, enums,
    constructor promotion (PHP 8.0+), and visibility modifiers.
    """

    VERSION = "1.5.0"  # Retain named Laravel service receivers in app(Service::class)->method().

    @property
    def language_name(self) -> str:
        return "php"

    @property
    def file_extensions(self) -> list[str]:
        return [".php"]

    def extract_symbols(self, tree, source: bytes, file_path: str) -> list[dict]:
        symbols = []
        self._current_namespace = None
        self._pending_inherits = []
        self._walk_symbols(tree.root_node, source, symbols, parent_name=None)
        return symbols

    def extract_references(self, tree, source: bytes, file_path: str) -> list[dict]:
        refs = _ReferenceState()
        self._walk_refs(tree.root_node, source, refs, scope_name=None)
        refs.rows.extend(getattr(self, "_pending_inherits", []))
        self._pending_inherits = []
        return refs.rows

    def get_docstring(self, node, source: bytes) -> str | None:
        """PHPDoc: /** ... */ comment before node."""
        prev = node.prev_sibling
        if prev and prev.type == "comment":
            text = self.node_text(prev, source).strip()
            if text.startswith("/**"):
                text = text[3:]
                if text.endswith("*/"):
                    text = text[:-2]
                return text.strip()
        return None

    def _qualify(self, name: str) -> str:
        """Prepend current namespace to a name."""
        ns = getattr(self, "_current_namespace", None)
        if ns:
            return f"{ns}\\{name}"
        return name

    def _get_visibility(self, node, source) -> str:
        """Extract visibility modifier from a declaration's children."""
        for child in node.children:
            if child.type == "visibility_modifier":
                text = self.node_text(child, source)
                if "private" in text:
                    return "private"
                if "protected" in text:
                    return "protected"
                if "public" in text:
                    return "public"
        return "public"

    def _has_modifier(self, node, source, modifier: str) -> bool:
        for child in node.children:
            if child.type in (
                "static_modifier",
                "readonly_modifier",
                "abstract_modifier",
                "final_modifier",
            ):
                if modifier in self.node_text(child, source):
                    return True
            if child.type == "visibility_modifier" and modifier in self.node_text(child, source):
                return True
        return False

    # ---- Symbol extraction ----

    def _walk_symbols(self, node, source, symbols, parent_name):
        for child in node.children:
            ntype = child.type
            if ntype == "namespace_definition":
                self._extract_namespace(child, source, symbols)
            elif ntype == "class_declaration":
                self._extract_class(child, source, symbols, parent_name, kind="class")
            elif ntype == "interface_declaration":
                self._extract_class(child, source, symbols, parent_name, kind="interface")
            elif ntype == "trait_declaration":
                self._extract_class(child, source, symbols, parent_name, kind="interface")
            elif ntype == "enum_declaration":
                self._extract_enum(child, source, symbols, parent_name)
            elif ntype == "function_definition":
                self._extract_function(child, source, symbols, parent_name)
            elif ntype == "method_declaration":
                self._extract_method(child, source, symbols, parent_name)
            elif ntype == "property_declaration":
                self._extract_property(child, source, symbols, parent_name)
            elif ntype == "const_declaration":
                self._extract_const(child, source, symbols, parent_name)
            elif ntype in ("declaration_list", "program", "compound_statement"):
                # Recurse into bodies
                self._walk_symbols(child, source, symbols, parent_name)

    def _extract_namespace(self, node, source, symbols):
        """Extract namespace and set as current context."""
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = self.node_text(name_node, source)
        self._current_namespace = name

        symbols.append(
            self._make_symbol(
                name=name,
                kind="module",
                line_start=node.start_point[0] + 1,
                line_end=node.end_point[0] + 1,
                signature=f"namespace {name}",
                is_exported=True,
            )
        )

        # Walk the namespace body
        body = node.child_by_field_name("body")
        if body:
            self._walk_symbols(body, source, symbols, parent_name=None)
        else:
            # Namespace without braces — rest of file belongs to it
            for child in node.children:
                if child.type not in ("namespace", "name", "namespace_name", ";"):
                    self._walk_symbols(child, source, symbols, parent_name=None)

    def _extract_class(self, node, source, symbols, parent_name, kind="class"):
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = self.node_text(name_node, source)
        vis = self._get_visibility(node, source)
        qualified = f"{parent_name}\\{name}" if parent_name else self._qualify(name)

        sig = f"{kind} {name}"

        # Base class (extends)
        for child in node.children:
            if child.type == "base_clause":
                sig += f" {self.node_text(child, source)}"
                self._collect_type_refs(child, source, "inherits", node.start_point[0] + 1, qualified)
            elif child.type == "class_interface_clause":
                sig += f" {self.node_text(child, source)}"
                self._collect_type_refs(child, source, "implements", node.start_point[0] + 1, qualified)

        is_abstract = self._has_modifier(node, source, "abstract")
        is_final = self._has_modifier(node, source, "final")
        if is_abstract:
            sig = "abstract " + sig
        if is_final:
            sig = "final " + sig

        symbols.append(
            self._make_symbol(
                name=name,
                kind=kind,
                line_start=node.start_point[0] + 1,
                line_end=node.end_point[0] + 1,
                qualified_name=qualified,
                signature=sig,
                docstring=self.get_docstring(node, source),
                visibility=vis,
                is_exported=True,
                parent_name=parent_name,
            )
        )

        # Walk class body
        body = node.child_by_field_name("body")
        if body:
            self._walk_symbols(body, source, symbols, qualified)
            # Also extract constructor-promoted properties
            self._extract_promoted_properties(body, source, symbols, qualified)

    def _extract_enum(self, node, source, symbols, parent_name):
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = self.node_text(name_node, source)
        qualified = f"{parent_name}\\{name}" if parent_name else self._qualify(name)
        sig = f"enum {name}"

        # Backed enum type (e.g., enum Status: string)
        for child in node.children:
            if child.type == ":":
                # Next sibling is the type
                idx = node.children.index(child)
                if idx + 1 < len(node.children):
                    type_node = node.children[idx + 1]
                    sig += f": {self.node_text(type_node, source)}"
                break
            elif child.type == "class_interface_clause":
                sig += f" {self.node_text(child, source)}"
                self._collect_type_refs(child, source, "implements", node.start_point[0] + 1, qualified)

        symbols.append(
            self._make_symbol(
                name=name,
                kind="enum",
                line_start=node.start_point[0] + 1,
                line_end=node.end_point[0] + 1,
                qualified_name=qualified,
                signature=sig,
                docstring=self.get_docstring(node, source),
                visibility="public",
                is_exported=True,
                parent_name=parent_name,
            )
        )

        # Walk enum body for cases and methods
        body = node.child_by_field_name("body")
        if body:
            for child in body.children:
                if child.type == "enum_case":
                    self._extract_enum_case(child, source, symbols, qualified)
                elif child.type == "method_declaration":
                    self._extract_method(child, source, symbols, qualified)
                elif child.type == "const_declaration":
                    self._extract_const(child, source, symbols, qualified)
            # Also check for use_declaration (trait use inside enum)
            for child in body.children:
                if child.type == "use_declaration":
                    pass  # Handled in reference extraction

    def _extract_enum_case(self, node, source, symbols, parent_name):
        """Extract enum case as a constant."""
        name_node = node.child_by_field_name("name")
        if name_node is None:
            # Fallback: look for first identifier child
            for child in node.children:
                if child.type == "name":
                    name_node = child
                    break
        if name_node is None:
            return
        name = self.node_text(name_node, source)
        symbols.append(
            self._make_symbol(
                name=name,
                kind="constant",
                line_start=node.start_point[0] + 1,
                line_end=node.end_point[0] + 1,
                qualified_name=f"{parent_name}\\{name}",
                parent_name=parent_name,
                visibility="public",
                is_exported=True,
            )
        )

    def _extract_function(self, node, source, symbols, parent_name):
        """Extract top-level function."""
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = self.node_text(name_node, source)
        params = node.child_by_field_name("parameters")
        ret = node.child_by_field_name("return_type")

        sig = f"function {name}({self._params_text(params, source)})"
        if ret:
            sig += f": {self.node_text(ret, source)}"

        qualified = f"{parent_name}\\{name}" if parent_name else self._qualify(name)
        symbols.append(
            self._make_symbol(
                name=name,
                kind="function",
                line_start=node.start_point[0] + 1,
                line_end=node.end_point[0] + 1,
                qualified_name=qualified,
                signature=sig,
                docstring=self.get_docstring(node, source),
                visibility="public",
                is_exported=True,
                parent_name=parent_name,
            )
        )

    def _extract_method(self, node, source, symbols, parent_name):
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = self.node_text(name_node, source)
        vis = self._get_visibility(node, source)
        params = node.child_by_field_name("parameters")
        ret = node.child_by_field_name("return_type")

        sig = f"function {name}({self._params_text(params, source)})"
        if ret:
            sig += f": {self.node_text(ret, source)}"

        if self._has_modifier(node, source, "static"):
            sig = "static " + sig
        if self._has_modifier(node, source, "abstract"):
            sig = "abstract " + sig
        sig = f"{vis} {sig}"

        qualified = f"{parent_name}\\{name}" if parent_name else self._qualify(name)
        symbols.append(
            self._make_symbol(
                name=name,
                kind="method",
                line_start=node.start_point[0] + 1,
                line_end=node.end_point[0] + 1,
                qualified_name=qualified,
                signature=sig,
                docstring=self.get_docstring(node, source),
                visibility=vis,
                is_exported=vis == "public",
                parent_name=parent_name,
            )
        )

    def _extract_property(self, node, source, symbols, parent_name):
        """Extract property declarations, stripping $ prefix."""
        vis = self._get_visibility(node, source)
        is_static = self._has_modifier(node, source, "static")
        is_readonly = self._has_modifier(node, source, "readonly")

        for child in node.children:
            if child.type == "property_element":
                var_node = child.child_by_field_name("name") or _find_child_type(child, "variable_name")
                if var_node is None:
                    continue
                raw_name = self.node_text(var_node, source)
                name = raw_name.lstrip("$")
                sig = f"{vis} {raw_name}"
                if is_static:
                    sig = "static " + sig
                if is_readonly:
                    sig = "readonly " + sig

                qualified = f"{parent_name}\\{name}" if parent_name else name
                symbols.append(
                    self._make_symbol(
                        name=name,
                        kind="property",
                        line_start=node.start_point[0] + 1,
                        line_end=node.end_point[0] + 1,
                        qualified_name=qualified,
                        signature=sig,
                        visibility=vis,
                        is_exported=vis == "public",
                        parent_name=parent_name,
                    )
                )
            elif child.type == "variable_name":
                raw_name = self.node_text(child, source)
                name = raw_name.lstrip("$")
                sig = f"{vis} {raw_name}"
                if is_static:
                    sig = "static " + sig
                if is_readonly:
                    sig = "readonly " + sig

                qualified = f"{parent_name}\\{name}" if parent_name else name
                symbols.append(
                    self._make_symbol(
                        name=name,
                        kind="property",
                        line_start=node.start_point[0] + 1,
                        line_end=node.end_point[0] + 1,
                        qualified_name=qualified,
                        signature=sig,
                        visibility=vis,
                        is_exported=vis == "public",
                        parent_name=parent_name,
                    )
                )

    def _extract_const(self, node, source, symbols, parent_name):
        """Extract class or file-level const declarations."""
        vis = self._get_visibility(node, source)
        for child in node.children:
            if child.type == "const_element":
                name_node = child.child_by_field_name("name") or _find_child_type(child, "name")
                if name_node is None:
                    continue
                name = self.node_text(name_node, source)
                qualified = f"{parent_name}\\{name}" if parent_name else self._qualify(name)
                symbols.append(
                    self._make_symbol(
                        name=name,
                        kind="constant",
                        line_start=node.start_point[0] + 1,
                        line_end=node.end_point[0] + 1,
                        qualified_name=qualified,
                        signature=f"const {name}",
                        visibility=vis,
                        is_exported=vis == "public",
                        parent_name=parent_name,
                    )
                )

    def _extract_promoted_properties(self, body, source, symbols, parent_name):
        """Extract constructor-promoted parameters (PHP 8.0+).

        In `__construct(private string $name)`, $name is both a param
        and a property.
        """
        for child in body.children:
            if child.type != "method_declaration":
                continue
            name_node = child.child_by_field_name("name")
            if name_node is None or self.node_text(name_node, source) != "__construct":
                continue
            params = child.child_by_field_name("parameters")
            if params is None:
                continue
            for param in params.children:
                if param.type not in ("simple_parameter", "property_promotion_parameter"):
                    continue
                # Check if this parameter has a visibility modifier (promoted)
                has_vis = False
                vis = "public"
                for sub in param.children:
                    if sub.type == "visibility_modifier":
                        has_vis = True
                        vis = self.node_text(sub, source)
                        break
                if not has_vis:
                    continue
                # Find variable name
                var_node = None
                for sub in param.children:
                    if sub.type == "variable_name":
                        var_node = sub
                        break
                if var_node is None:
                    continue
                raw_name = self.node_text(var_node, source)
                name = raw_name.lstrip("$")
                qualified = f"{parent_name}\\{name}"
                symbols.append(
                    self._make_symbol(
                        name=name,
                        kind="property",
                        line_start=param.start_point[0] + 1,
                        line_end=param.end_point[0] + 1,
                        qualified_name=qualified,
                        signature=f"promoted {raw_name}",
                        visibility=vis,
                        is_exported=vis == "public",
                        parent_name=parent_name,
                    )
                )

    def _collect_type_refs(self, node, source, kind, line, source_name):
        """Recursively collect name/qualified_name nodes as references."""
        for child in node.children:
            if child.type in ("name", "qualified_name"):
                target = self.node_text(child, source)
                # Use last segment for matching
                short = target.rsplit("\\", 1)[-1] if "\\" in target else target
                self._pending_inherits.append(
                    self._make_reference(
                        target_name=short,
                        kind=kind,
                        line=line,
                        source_name=source_name,
                    )
                )
            else:
                self._collect_type_refs(child, source, kind, line, source_name)

    # ---- Reference extraction ----

    def _walk_refs(self, node, source, refs, scope_name, namespace=None):
        if node.type == "program" or (node.type == "compound_statement" and node.parent.type == "namespace_definition"):
            # A local function can be declared after its caller. Conservatively
            # decline the helper throughout a block that declares its own app().
            refs.defines_app = any(
                child.type == "function_definition" and (self._named_child_text(child, source) or "").lower() == "app"
                for child in node.named_children
            )
        for child in node.children:
            # A semicolon namespace owns subsequent declarations, which are
            # siblings in the tree. Leave file-scope imports and calls alone.
            if child.type == "namespace_definition":
                refs.namespace = self._named_child_text(child, source) or ""
                refs.aliases.clear()
                refs.imports_app = False
                if child.child_by_field_name("body") is None:
                    namespace = refs.namespace
                    continue
            if self._extract_reference_that_owns_recursion(child, source, refs, scope_name):
                continue
            new_scope = self._scope_that_preserves_reference_owner(child, source, scope_name)
            if child.type in ("class_declaration", "trait_declaration", "enum_declaration"):
                local = self._class_context(child, source, refs)
                self._walk_refs(child, source, local, new_scope, namespace)
                continue
            context = self._receiver_context(child, refs)
            # Call resolution matches qualified owners. Class-level references
            # resolve by short name, otherwise a property can steal the edge.
            if namespace and child.type in ("method_declaration", "function_definition") and new_scope:
                new_scope = self._nested_reference_scope(namespace, new_scope)
                self._walk_refs(child, source, context, new_scope)
            else:
                self._walk_refs(child, source, context, new_scope, namespace)

    @staticmethod
    def _receiver_context(node, refs):
        # A non-static closure inherits its enclosing method's receiver. A
        # static closure retains access to self::, but does not bind $this.
        if node.type == "anonymous_class" or (node.type == "function_definition" and refs.methods):
            return replace(refs, methods={}, property_types={}, has_this=False)
        if node.type in ("method_declaration", "arrow_function", "anonymous_function"):
            if refs.has_this and _find_child_type(node, "static_modifier"):
                return replace(refs, has_this=False)
        return refs

    def _class_context(self, node, source, refs):
        """Collect direct $this bindings once per class, regardless of declaration order."""
        local = replace(refs, methods={}, property_types={}, has_this=True)
        body = node.child_by_field_name("body")
        name = self._named_child_text(node, source)
        if body is None or not name:
            return local
        owner = f"{refs.namespace}\\{name}" if refs.namespace else name
        for member in body.named_children:
            if member.type == "method_declaration":
                method = self._named_child_text(member, source)
                if not method:
                    continue
                local.methods[method.lower()] = f"{owner}\\{method}"
                params = member.child_by_field_name("parameters")
                if method.lower() == "__construct" and params:
                    for param in params.named_children:
                        if param.type == "property_promotion_parameter":
                            self._remember_property(param, param, source, local)
            elif member.type == "property_declaration":
                for prop in member.named_children:
                    if prop.type == "property_element":
                        self._remember_property(member, prop, source, local)
        return local

    def _remember_property(self, declaration, prop, source, refs):
        name = self._named_child_text(prop, source)
        if not name:
            return
        key = name.lstrip("$")
        # A known property with no single named receiver must never fall
        # through to a repository-wide method match.
        refs.property_types[key] = None
        node = declaration.child_by_field_name("type")
        if node is None or _find_child_type(declaration, "static_modifier"):
            return
        if node.type == "optional_type":
            node = _find_child_type(node, "named_type")
        if node is None or node.type != "named_type" or node.has_error:
            return
        raw = self.node_text(node, source)
        if raw.lower() not in ("self", "parent", "static"):
            refs.property_types[key] = refs.class_path(raw)

    def _extract_reference_that_owns_recursion(self, node, source, refs, scope_name):
        """Extract terminal reference nodes whose helpers recurse into arguments."""
        ntype = node.type
        if ntype == "namespace_use_declaration":
            self._extract_use_import(node, source, refs, scope_name)
            return True
        if ntype == "use_declaration":
            # Trait use inside class body: use HasFactory, SoftDeletes;
            self._extract_trait_use(node, source, refs, scope_name)
            return True
        if ntype == "nullsafe_member_access_expression":
            self._refs_in_skipped_expression(node, source, refs, scope_name)
            return True
        if ntype in ("member_call_expression", "nullsafe_member_call_expression"):
            self._extract_member_call(node, source, refs, scope_name)
            return True
        if ntype == "scoped_call_expression":
            self._extract_scoped_call(node, source, refs, scope_name)
            return True
        if ntype == "object_creation_expression":
            self._extract_new(node, source, refs, scope_name)
            return True
        if ntype == "function_call_expression":
            self._extract_function_call(node, source, refs, scope_name)
            return True
        if ntype == "class_constant_access_expression":
            # Only the `X::class` magic-constant form owns its recursion
            # (and emits a class reference). Every other class-constant
            # access (`X::SOME_CONST`, `self::class`, `$obj::class`) returns
            # False so the walk recurses exactly as it did before this
            # handler existed — keeping non-`::class` behaviour byte-identical.
            return self._extract_class_constant_ref(node, source, refs, scope_name)
        return False

    def _scope_that_preserves_reference_owner(self, node, source, scope_name):
        """Return the scope descendants should use for reference ownership."""
        ntype = node.type
        if ntype == "namespace_definition":
            return self._named_child_text(node, source) or scope_name
        if ntype in (
            "class_declaration",
            "interface_declaration",
            "trait_declaration",
            "enum_declaration",
            "method_declaration",
            "function_definition",
        ):
            return self._nested_reference_scope(scope_name, self._named_child_text(node, source))
        return scope_name

    def _named_child_text(self, node, source):
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return None
        return self.node_text(name_node, source)

    def _nested_reference_scope(self, scope_name, child_name):
        if child_name is None:
            return scope_name
        return f"{scope_name}\\{child_name}" if scope_name else child_name

    def _use_clause_target(self, clause_node, source):
        """Extract (target_name, import_path) from a namespace_use_clause."""
        name_node = _find_child_type(clause_node, "qualified_name") or _find_child_type(clause_node, "name")
        if name_node is None:
            return None, None
        path = self.node_text(name_node, source)
        target = path.rsplit("\\", 1)[-1] if "\\" in path else path
        alias_node = clause_node.child_by_field_name("alias")
        if alias_node:
            target = self.node_text(alias_node, source)
        else:
            legacy = _find_child_type(clause_node, "namespace_aliasing_clause")
            alias_node = _find_child_type(legacy, "name") if legacy else None
            if alias_node:
                target = self.node_text(alias_node, source)
        return target, path

    def _extract_use_import(self, node, source, refs, scope_name):
        """Extract `use App\\Models\\User;` and `use App\\Models\\{User, Post};`."""
        line = node.start_point[0] + 1
        group = _find_child_type(node, "namespace_use_group")
        prefix = ""
        if group:
            prefix_node = next(
                (n for n in node.children if n.type in ("namespace_name", "qualified_name", "name")), None
            )
            if prefix_node:
                prefix = self.node_text(prefix_node, source) + "\\"
        for child in (group or node).children:
            if child.type == "namespace_use_clause":
                target, path = self._use_clause_target(child, source)
            elif child.type in ("qualified_name", "name"):
                path = self.node_text(child, source)
                target = path.rsplit("\\", 1)[-1]
            else:
                continue
            if not target or not path:
                continue
            path = prefix + path
            # PHP keeps class, function and constant imports in different tables.
            kinds = {n.type for n in (*node.children, *child.children)}
            if "function" in kinds and target.lower() == "app":
                refs.imports_app = True
            if "function" not in kinds and "const" not in kinds:
                refs.aliases[target.lower()] = path.lstrip("\\")
            refs.rows.append(
                self._make_reference(
                    target_name=path.rsplit("\\", 1)[-1],
                    kind="import",
                    line=line,
                    source_name=scope_name,
                    import_path=path,
                )
            )

    def _extract_trait_use(self, node, source, refs, scope_name):
        """Extract `use HasFactory, SoftDeletes;` inside class body."""
        for child in node.children:
            if child.type in ("name", "qualified_name"):
                target = self.node_text(child, source)
                short = target.rsplit("\\", 1)[-1] if "\\" in target else target
                refs.rows.append(
                    self._make_reference(
                        target_name=short,
                        kind="uses_trait",
                        line=node.start_point[0] + 1,
                        source_name=scope_name,
                    )
                )

    def _refs_in_skipped_expression(self, node, source, refs, scope_name):
        """Recover explicit owners without guessing calls on intermediate receivers.

        A call handler normally owns only the final call and its arguments.
        For app(Service::class)->run(), the receiver still references Service.
        Search only the subtree the handler skips, once per chain.
        """
        # A chained receiver can contain a static call inside a callback.
        if node is None or (
            source.find(b"::", node.start_byte, node.end_byte) < 0
            and source.find(b"->", node.start_byte, node.end_byte) < 0
        ):
            return
        pending = [(node, scope_name, refs)]
        while pending:
            current, owner, context = pending.pop()
            if current.type == "class_constant_access_expression":
                if self._extract_class_constant_ref(current, source, context, owner):
                    continue
            elif current.type == "scoped_call_expression":
                # This walk already visits the arguments and receiver exactly once.
                self._record_scoped_call(current, source, context, owner, named_only=True)
            elif current.type in ("member_call_expression", "nullsafe_member_call_expression"):
                self._record_member_call(current, source, context, owner, named_only=True)
            owner = self._scope_that_preserves_reference_owner(current, source, owner)
            context = self._receiver_context(current, context)
            pending.extend((child, owner, context) for child in reversed(current.named_children))

    def _extract_member_call(self, node, source, refs, scope_name):
        """Extract $obj->method() calls."""
        self._refs_in_skipped_expression(node.child_by_field_name("object"), source, refs, scope_name)
        self._record_member_call(node, source, refs, scope_name, named_only=False)
        args = node.child_by_field_name("arguments")
        if args:
            self._walk_refs(args, source, refs, scope_name)

    def _laravel_app_receiver(self, receiver, source, refs):
        """Infer the requested service for a direct Laravel app(Service::class) call."""
        fn = receiver.child_by_field_name("function")
        if fn is None or fn.type not in ("name", "qualified_name") or refs.defines_app:
            return None
        helper = self.node_text(fn, source).lower()
        if helper not in ("app", "\\app") or (helper == "app" and refs.imports_app):
            return None
        # A class literal in a factory argument alone says nothing about its
        # return type. Require evidence of Illuminate in this namespace section.
        if not any(path.lower().startswith("illuminate\\") for path in refs.aliases.values()):
            return None
        args = receiver.child_by_field_name("arguments")
        if args is None or args.has_error or args.named_child_count != 1:
            return None
        arg = args.named_children[0]
        if arg.type != "argument" or arg.named_child_count != 1:
            return None
        literal = arg.named_children[0]
        if literal.type != "class_constant_access_expression":
            return None
        name = self._class_literal_name(literal, source)
        return refs.class_path(name) if name else None

    def _record_member_call(self, node, source, refs, scope_name, *, named_only):
        receiver = node.child_by_field_name("object")
        name_node = node.child_by_field_name("name")
        if receiver is None or name_node is None or name_node.type != "name":
            return
        name = self.node_text(name_node, source)
        target = None
        while receiver.type == "parenthesized_expression" and receiver.named_child_count == 1:
            receiver = receiver.named_children[0]
        if receiver.type == "variable_name" and self.node_text(receiver, source) == "$this":
            if not refs.has_this:
                return
            target = refs.methods.get(name.lower())
        elif receiver.type == "function_call_expression":
            cls = self._laravel_app_receiver(receiver, source, refs)
            if cls:
                target = f"{cls}\\{name}"
        elif receiver.type == "object_creation_expression":
            cls = next(
                (
                    child
                    for child in receiver.named_children
                    if child.type in ("name", "qualified_name", "relative_name")
                ),
                None,
            )
            if cls is not None:
                target = f"{refs.class_path(self.node_text(cls, source))}\\{name}"
        elif receiver.type in ("member_access_expression", "nullsafe_member_access_expression"):
            owner = receiver.child_by_field_name("object")
            prop = receiver.child_by_field_name("name")
            if owner and owner.type == "variable_name" and self.node_text(owner, source) == "$this":
                if not refs.has_this or prop is None or prop.type != "name":
                    return
                key = self.node_text(prop, source)
                if key in refs.property_types:
                    cls = refs.property_types[key]
                    if not cls:
                        return
                    target = f"{cls}\\{name}"
        if named_only and not target:
            return
        args = node.child_by_field_name("arguments")
        as_callable = args is not None and _find_child_type(args, "variadic_placeholder") is not None
        refs.rows.append(
            self._make_reference(
                target_name=target or name,
                kind="reference" if as_callable else "call",
                line=name_node.start_point[0] + 1,
                source_name=scope_name,
            )
        )

    def _extract_scoped_call(self, node, source, refs, scope_name):
        """Extract ClassName::method() static calls."""
        scope_node = node.child_by_field_name("scope")
        self._refs_in_skipped_expression(scope_node, source, refs, scope_name)
        self._record_scoped_call(node, source, refs, scope_name, named_only=False)
        args = node.child_by_field_name("arguments")
        if args:
            self._walk_refs(args, source, refs, scope_name)

    def _record_scoped_call(self, node, source, refs, scope_name, *, named_only):
        scope_node = node.child_by_field_name("scope")
        name_node = node.child_by_field_name("name")
        args = node.child_by_field_name("arguments")
        if name_node is None or name_node.type != "name" or scope_node is None:
            return
        # Foo::method(...) creates a callable. Foo::method(...$args) invokes it.
        as_callable = args is not None and _find_child_type(args, "variadic_placeholder") is not None
        name = self.node_text(name_node, source)
        if scope_node.type in ("name", "qualified_name", "relative_name"):
            owner = refs.class_path(self.node_text(scope_node, source))
            name = f"{owner}.{name}"
        elif (
            scope_node.type == "relative_scope"
            and self.node_text(scope_node, source).lower() == "self"
            and name.lower() in refs.methods
        ):
            name = refs.methods[name.lower()]
        elif named_only or as_callable or scope_node.type != "relative_scope":
            return
        refs.rows.append(
            self._make_reference(
                target_name=name,
                kind="reference" if as_callable else "call",
                line=node.start_point[0] + 1,
                source_name=scope_name,
            )
        )

    def _class_literal_name(self, node, source):
        """Return the written class name in a literal X::class, excluding dynamic and relative scopes."""
        children = node.children
        if not children or children[0].type not in ("name", "qualified_name"):
            return None
        if children[-1].type != "name" or self.node_text(children[-1], source) != "class":
            return None
        return self.node_text(children[0], source)

    def _extract_class_constant_ref(self, node, source, refs, scope_name) -> bool:
        """Extract the ``ClassName::class`` constant-expression reference.

        tree-sitter-php parses ``X::class`` as a
        ``class_constant_access_expression`` with *positional* children
        ``[scope, '::', name]`` — note it does NOT expose ``scope`` / ``name``
        *fields* the way ``scoped_call_expression`` does, so we read the
        children by position: the constant name is the last child, the
        left-hand class is the first.

        Motivation (measured FP): a class referenced ONLY via ``X::class`` —
        Laravel ``$casts = ['col' => MyCast::class]``, ``$dispatchesEvents``,
        provider ``$bindings``, config arrays — otherwise produced no inbound
        edge, so ``roam dead`` falsely labelled it unreferenced / safe to
        delete. The expression names the class without invoking a constructor,
        so emit a reference to ``X`` in its declaring scope.

        Conservative firing rules (highest-blast-radius core parser change):
          * Fire ONLY for the magic ``::class`` form (constant name == ``class``).
            Other class constants (``X::SOME_CONST``) emit nothing.
          * Skip ``self::class`` / ``static::class`` / ``parent::class`` — their
            left-hand side is a ``relative_scope`` node, not a class name
            (mirrors how ``_extract_scoped_call`` skips self/static/parent).
          * Skip dynamic scopes (``$obj::class``) — only a plain ``name`` or
            ``qualified_name`` left-hand side resolves to a static class.

        Returns True only when a reference is emitted (so the walker stops
        recursing into this node); returns False for every other form so the
        walk proceeds untouched.
        """
        target = self._class_literal_name(node, source)
        if not target:
            return False
        short = target.rsplit("\\", 1)[-1] if "\\" in target else target
        if not short:
            return False
        refs.rows.append(
            self._make_reference(
                target_name=short,
                kind="reference",
                line=node.start_point[0] + 1,
                source_name=scope_name,
            )
        )
        return True

    def _extract_new(self, node, source, refs, scope_name):
        """Extract `new ClassName()` constructor calls."""
        # tree-sitter-php uses child[1] for the class name typically
        for child in node.children:
            if child.type in ("name", "qualified_name"):
                target = self.node_text(child, source)
                short = target.rsplit("\\", 1)[-1] if "\\" in target else target
                refs.rows.append(
                    self._make_reference(
                        target_name=short,
                        kind="call",
                        line=node.start_point[0] + 1,
                        source_name=scope_name,
                    )
                )
                break
        args = node.child_by_field_name("arguments")
        if args:
            self._walk_refs(args, source, refs, scope_name)
        else:
            # Some PHP grammars leave constructor arguments unlabelled.
            self._refs_in_skipped_expression(_find_child_type(node, "arguments"), source, refs, scope_name)

    def _extract_function_call(self, node, source, refs, scope_name):
        """Extract free function calls like helper(), view(), etc."""
        fn_node = node.child_by_field_name("function")
        if fn_node is None:
            return
        name = self.node_text(fn_node, source)
        # Skip variable function calls like $callback()
        if name.startswith("$"):
            self._refs_in_skipped_expression(node, source, refs, scope_name)
            return
        short = name.rsplit("\\", 1)[-1] if "\\" in name else name
        refs.rows.append(
            self._make_reference(
                target_name=short,
                kind="call",
                line=node.start_point[0] + 1,
                source_name=scope_name,
            )
        )
        args = node.child_by_field_name("arguments")
        if args:
            self._walk_refs(args, source, refs, scope_name)


def _find_child_type(node, type_name: str):
    """Find first child of a given type."""
    for child in node.children:
        if child.type == type_name:
            return child
    return None
