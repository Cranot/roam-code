from __future__ import annotations

import os

from .javascript_lang import JavaScriptExtractor

# Built-in TypeScript / JavaScript type names that never create user-defined type edges.
# Includes primitives AND common globals/utility types so type_ref edges don't pollute
# the graph with unresolvable entries.
_TS_BUILTIN_TYPES = frozenset(
    {
        # Primitives
        "string",
        "number",
        "boolean",
        "void",
        "never",
        "any",
        "unknown",
        "object",
        "null",
        "undefined",
        "symbol",
        "bigint",
        # Built-in global types
        "Array",
        "Promise",
        "Map",
        "Set",
        "WeakMap",
        "WeakSet",
        "WeakRef",
        "Error",
        "Function",
        "Date",
        "RegExp",
        "URL",
        "Event",
        # TS utility types
        "Partial",
        "Required",
        "Readonly",
        "Record",
        "Pick",
        "Omit",
        "Exclude",
        "Extract",
        "NonNullable",
        "ReturnType",
        "InstanceType",
        "Parameters",
        "ConstructorParameters",
        "ThisType",
        "Awaited",
    }
)

# Tree-sitter node types that form a "type context" (never contain calls/values)
_TS_TYPE_CONTEXT_NODES = frozenset(
    {
        "type_annotation",
        "implements_clause",
        "type_parameters",
        "type_parameter",
        "constraint",
        "type_arguments",
        "union_type",
        "intersection_type",
        "parenthesized_type",
        "array_type",
        "predefined_type",
        "object_type",
        "tuple_type",
        "conditional_type",
        "mapped_type_clause",
        "literal_type",
        "index_type_query",
        "lookup_type",
        "template_literal_type",
        # Wave 8: type predicate return types — function (x: T): x is UserModel
        "type_predicate_annotation",
        "type_predicate",
        # Wave 9: tuple element wrappers and index signatures
        # rest_type covers ...OtherTypes in tuple position
        "rest_type",
        # optional_type covers MyType? in tuple position
        "optional_type",
        # index_signature is the container for both mapped-type clauses
        # ({ [K in keyof T]: V }) and regular index signatures ({ [k: string]: V })
        "index_signature",
        # Wave 10: function/constructor type expressions — the return type is a
        # direct type_identifier child of these nodes.  Without them in the set
        # the return-type identifier falls through to _walk_refs which never
        # emits type_ref edges for bare identifiers.
        # function_type covers: type F = (x: A) => ReturnType
        "function_type",
        # constructor_type covers: type C = new (x: A) => ReturnType
        "constructor_type",
        # Wave 11: template literal type substitutions — `prefix${MyType}suffix`
        # template_literal_type is already in the set (above); each ${...}
        # substitution inside it is a template_type node whose children are the
        # actual type identifiers.  Without template_type in the set those
        # identifiers are skipped when _walk_type_node iterates the children of
        # template_literal_type.
        "template_type",
        # Note: "asserts x is T" uses type_predicate (Wave 8), not a separate
        # asserts_type_predicate node — no such tree-sitter node type exists.
        # Wave 12: readonly tuple/array types — readonly [A, B] or readonly B[]
        # When used as a property type or function parameter (inside type_annotation),
        # the readonly_type node is not in a type-context path unless it is here.
        # Type aliases work via the _walk_refs fallback, but interface properties,
        # function params and class properties all go through _walk_type_node.
        "readonly_type",
    }
)


class TypeScriptExtractor(JavaScriptExtractor):
    """TypeScript extractor extending JavaScript with TS-specific constructs."""

    VERSION = "2.3.2"

    @property
    def language_name(self) -> str:
        return "typescript"

    @property
    def file_extensions(self) -> list[str]:
        return [".ts", ".tsx", ".mts", ".cts"]

    def extract_references(self, tree, source: bytes, file_path: str) -> list[dict]:
        from .js_module_use import inline_type_imports

        refs = super().extract_references(tree, source, file_path)
        if b"import" not in source or b"(" not in source:
            return refs
        modules = None
        for path, member, namespace in inline_type_imports(source, tree.root_node):
            if modules is None:
                modules = {(r["line"], r["target_name"]) for r in refs if r["kind"] == "module_import"}
            operand = member.parent
            key = (operand.start_point[0] + 1, path)
            if key not in modules:
                self._record_module_dependency(operand, path, refs)
                modules.add(key)
            name = self.node_text(member, source)
            # A local variable can share its name with an unrelated exported
            # constant. Prefer the enclosing callable before looking for a
            # top-level type declaration or variable.
            scope = self._call_scope(member, source)
            ancestor = member.parent
            while scope is None and ancestor is not None:
                if ancestor.type in {"type_alias_declaration", "interface_declaration", "variable_declarator"}:
                    declared = ancestor.child_by_field_name("name")
                    if declared is not None and declared.type in {"type_identifier", "identifier"}:
                        scope = self.node_text(declared, source)
                    break
                ancestor = ancestor.parent
            ref = self._make_reference(
                target_name=name, kind="type_ref", line=member.start_point[0] + 1, source_name=scope
            )
            # typeof import("m").X reads the value declaration in a type
            # position. X may also be exported as a distinct type alias.
            ref.update(binding_import_path=path, binding_export=name, binding_namespace=namespace)
            refs.append(ref)
        return refs

    def extract_symbols(self, tree, source: bytes, file_path: str) -> list[dict]:
        symbols = super().extract_symbols(tree, source, file_path)
        # Round 4 #10 / R-extended: Vue/Svelte SFCs don't define their
        # component as a top-level symbol — the component name lives in
        # the filename. Synthesise a "component" symbol so agents can
        # query `roam why MyDataManagementModal` and have it resolve.
        normalised = file_path.replace("\\", "/").lower()
        if normalised.endswith(".vue") or normalised.endswith(".svelte"):
            base = os.path.basename(file_path)
            stem, _ = os.path.splitext(base)
            if stem:
                synthetic = self._make_symbol(
                    name=stem,
                    kind="component",
                    qualified_name=stem,
                    line_start=1,
                    line_end=1,
                    signature=f"<{stem}/> ({normalised.rsplit('.', 1)[-1]} SFC)",
                    is_exported=True,
                    parent_name=None,
                )
                if synthetic and not any(s.get("name") == stem and s.get("kind") == "component" for s in symbols):
                    symbols.insert(0, synthetic)
        return symbols

    def _walk_symbols(self, node, source, file_path, symbols, parent_name, is_exported):
        for child in node.children:
            exported = is_exported or self._is_export_node(child)

            if child.type == "function_declaration":
                self._extract_function(child, source, symbols, parent_name, exported)
            elif child.type == "generator_function_declaration":
                self._extract_function(child, source, symbols, parent_name, exported, generator=True)
            elif child.type == "class_declaration":
                self._extract_class(child, source, file_path, symbols, parent_name, exported)
            elif child.type in ("lexical_declaration", "variable_declaration"):
                self._extract_variable_decl(child, source, file_path, symbols, parent_name, exported)
            elif child.type == "export_statement":
                self._walk_symbols(child, source, file_path, symbols, parent_name, is_exported=True)
            elif child.type == "interface_declaration":
                self._extract_interface(child, source, symbols, parent_name, exported)
            elif child.type == "type_alias_declaration":
                self._extract_type_alias(child, source, symbols, parent_name, exported)
            elif child.type == "enum_declaration":
                self._extract_enum(child, source, symbols, parent_name, exported)
            elif child.type == "abstract_class_declaration":
                self._extract_class(child, source, file_path, symbols, parent_name, exported)
            elif child.type == "expression_statement":
                ns_node = next((c for c in child.children if c.type == "internal_module"), None)
                if ns_node is not None:
                    self._extract_namespace(ns_node, source, file_path, symbols, parent_name, exported)
                else:
                    self._extract_module_exports(child, source, symbols, parent_name)
            elif child.type == "internal_module":
                self._extract_namespace(child, source, file_path, symbols, parent_name, exported)
            else:
                self._walk_symbols(child, source, file_path, symbols, parent_name, is_exported)

    def _extract_namespace(self, node, source, file_path, symbols, parent_name, is_exported):
        """Extract a TypeScript namespace/module declaration as a ``namespace``
        symbol and recurse into its body to collect nested members."""
        name_node = next((c for c in node.children if c.type == "identifier"), None)
        if name_node is None:
            return
        name = self.node_text(name_node, source)
        qualified = f"{parent_name}.{name}" if parent_name else name
        symbols.append(
            self._make_symbol(
                name=name,
                kind="namespace",
                line_start=node.start_point[0] + 1,
                line_end=node.end_point[0] + 1,
                qualified_name=qualified,
                signature=f"namespace {qualified}",
                is_exported=is_exported,
                parent_name=parent_name,
            )
        )
        body = next((c for c in node.children if c.type == "statement_block"), None)
        if body is not None:
            self._walk_symbols(body, source, file_path, symbols, qualified, is_exported=False)

    def _extract_interface(self, node, source, symbols, parent_name, is_exported):
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = self.node_text(name_node, source)
        sig = f"interface {name}"

        # Check for type parameters
        type_params = node.child_by_field_name("type_parameters")
        if type_params:
            sig += self.node_text(type_params, source)

        # Check for extends
        for child in node.children:
            if child.type == "extends_type_clause":
                sig += f" {self.node_text(child, source)}"
                break

        qualified = f"{parent_name}.{name}" if parent_name else name
        symbols.append(
            self._make_symbol(
                name=name,
                kind="interface",
                line_start=node.start_point[0] + 1,
                line_end=node.end_point[0] + 1,
                qualified_name=qualified,
                signature=sig,
                docstring=self.get_docstring(node, source),
                is_exported=is_exported,
                parent_name=parent_name,
            )
        )

        # Emit edges for interface extends (so roam impact tracks subtypes)
        for child in node.children:
            if child.type == "extends_type_clause":
                for extends_child in child.children:
                    base_name = None
                    if extends_child.type in ("type_identifier", "identifier"):
                        base_name = self.node_text(extends_child, source)
                    elif extends_child.type == "generic_type":
                        name_part = extends_child.child_by_field_name("name")
                        if name_part:
                            base_name = self.node_text(name_part, source)
                    if base_name:
                        if not hasattr(self, "_pending_inherits"):
                            self._pending_inherits = []
                        self._pending_inherits.append(
                            self._make_reference(
                                target_name=base_name,
                                kind="inherits",
                                line=node.start_point[0] + 1,
                                source_name=qualified,
                            )
                        )
                break

        # Extract interface members
        body = node.child_by_field_name("body")
        if body:
            self._extract_interface_members(body, source, symbols, qualified)

    def _extract_interface_members(self, body_node, source, symbols, interface_name):
        for child in body_node.children:
            if child.type in ("property_signature", "method_signature"):
                name_node = child.child_by_field_name("name")
                if name_node is None:
                    continue
                name = self.node_text(name_node, source)
                qualified = f"{interface_name}.{name}"

                if child.type == "method_signature":
                    params = child.child_by_field_name("parameters")
                    sig = f"{name}({self._params_text(params, source)})"
                    ret = child.child_by_field_name("return_type")
                    if ret:
                        ret_text = self.node_text(ret, source).lstrip(": ").lstrip(":")
                        sig += f": {ret_text}"
                    symbols.append(
                        self._make_symbol(
                            name=name,
                            kind="method",
                            line_start=child.start_point[0] + 1,
                            line_end=child.end_point[0] + 1,
                            qualified_name=qualified,
                            signature=sig,
                            parent_name=interface_name,
                        )
                    )
                else:
                    type_ann = child.child_by_field_name("type")
                    sig = name
                    if type_ann:
                        ta_text = self.node_text(type_ann, source).lstrip(": ").lstrip(":")
                        sig += f": {ta_text}"
                    symbols.append(
                        self._make_symbol(
                            name=name,
                            kind="property",
                            line_start=child.start_point[0] + 1,
                            line_end=child.end_point[0] + 1,
                            qualified_name=qualified,
                            signature=sig,
                            parent_name=interface_name,
                        )
                    )

    def _extract_type_alias(self, node, source, symbols, parent_name, is_exported):
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = self.node_text(name_node, source)
        sig = f"type {name}"

        type_params = node.child_by_field_name("type_parameters")
        if type_params:
            sig += self.node_text(type_params, source)

        value = node.child_by_field_name("value")
        if value:
            val_text = self.node_text(value, source)
            if len(val_text) <= 80:
                sig += f" = {val_text}"

        qualified = f"{parent_name}.{name}" if parent_name else name
        symbols.append(
            self._make_symbol(
                name=name,
                kind="type_alias",
                line_start=node.start_point[0] + 1,
                line_end=node.end_point[0] + 1,
                qualified_name=qualified,
                signature=sig,
                docstring=self.get_docstring(node, source),
                is_exported=is_exported,
                parent_name=parent_name,
            )
        )

    def _extract_enum(self, node, source, symbols, parent_name, is_exported):
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = self.node_text(name_node, source)

        # Check for const enum
        is_const = any(
            child.type == "const" or self.node_text(child, source) == "const"
            for child in node.children
            if child != node.child_by_field_name("name") and child != node.child_by_field_name("body")
        )
        sig = f"{'const ' if is_const else ''}enum {name}"

        qualified = f"{parent_name}.{name}" if parent_name else name
        symbols.append(
            self._make_symbol(
                name=name,
                kind="enum",
                line_start=node.start_point[0] + 1,
                line_end=node.end_point[0] + 1,
                qualified_name=qualified,
                signature=sig,
                docstring=self.get_docstring(node, source),
                is_exported=is_exported,
                parent_name=parent_name,
            )
        )

        # Extract enum members
        body = node.child_by_field_name("body")
        if body:
            for child in body.children:
                if child.type == "enum_assignment" or child.type == "property_identifier":
                    mem_name = None
                    if child.type == "property_identifier":
                        mem_name = self.node_text(child, source)
                    elif child.type == "enum_assignment":
                        n = child.child_by_field_name("name")
                        if n:
                            mem_name = self.node_text(n, source)
                    if mem_name:
                        symbols.append(
                            self._make_symbol(
                                name=mem_name,
                                kind="field",
                                line_start=child.start_point[0] + 1,
                                line_end=child.end_point[0] + 1,
                                qualified_name=f"{qualified}.{mem_name}",
                                parent_name=qualified,
                            )
                        )

    def _extract_function(self, node, source, symbols, parent_name, is_exported, generator=False):
        """Override to include type annotations."""
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = self.node_text(name_node, source)
        params = node.child_by_field_name("parameters")
        prefix = "function*" if generator else "function"
        sig = f"{prefix} {name}({self._params_text(params, source)})"

        # Add type parameters
        type_params = node.child_by_field_name("type_parameters")
        if type_params:
            sig = f"{prefix} {name}{self.node_text(type_params, source)}({self._params_text(params, source)})"

        # Add return type
        ret = node.child_by_field_name("return_type")
        if ret:
            sig += f": {self.node_text(ret, source)}"

        # Check for decorators
        decorators = self._get_ts_decorators(node, source)
        if decorators:
            sig = "\n".join(decorators) + "\n" + sig

        qualified = f"{parent_name}.{name}" if parent_name else name
        symbols.append(
            self._make_symbol(
                name=name,
                kind="function",
                line_start=node.start_point[0] + 1,
                line_end=node.end_point[0] + 1,
                qualified_name=qualified,
                signature=sig,
                docstring=self.get_docstring(node, source),
                is_exported=is_exported,
                parent_name=parent_name,
            )
        )

    def _get_ts_decorators(self, node, source) -> list[str]:
        decorators = []
        for child in node.children:
            if child.type == "decorator":
                decorators.append(self.node_text(child, source))
        return decorators

    def _extract_call(self, node, source, refs, scope_name):
        self._invocation_type_refs(node, source, refs, scope_name)
        super()._extract_call(node, source, refs, scope_name)

    def _extract_new(self, node, source, refs, scope_name):
        self._invocation_type_refs(node, source, refs, scope_name)
        super()._extract_new(node, source, refs, scope_name)

    def _invocation_type_refs(self, node, source, refs, scope_name):
        """Bind explicit call/constructor type arguments separately from runtime arguments.

        The JS walker visits only the callee and value arguments. Limit these
        additional edges to simple module types and imports. In particular a
        function's type parameter must not pick up a like-named imported type.
        """
        args = node.child_by_field_name("type_arguments")
        if args is None:
            return
        pending = list(reversed(args.named_children))
        while pending:
            child = pending.pop()
            if child.type in {"function_type", "constructor_type", "call_signature", "method_signature"}:
                # Callback-local generics can shadow module names. Leave those
                # signatures to a scope-aware type checker.
                if child.child_by_field_name("type_parameters") is None:
                    pending.extend(reversed(child.named_children))
                continue
            if child.type in {
                "array_type",
                "formal_parameters",
                "generic_type",
                "index_type_query",
                "intersection_type",
                "lookup_type",
                "object_type",
                "optional_parameter",
                "optional_type",
                "parenthesized_type",
                "property_signature",
                "readonly_type",
                "required_parameter",
                "rest_type",
                "tuple_type",
                "type_annotation",
                "type_arguments",
                "union_type",
            }:
                pending.extend(reversed(child.named_children))
                continue
            if child.type != "type_identifier":
                continue
            name = self.node_text(child, source)
            binding = self._lexical_binding(node, name, source, type_only=True)
            imported = self._member_imports.get(name)
            if binding is not None:
                decl = binding.declaration
                parent = decl.parent
                if parent is not None and parent.type == "export_statement":
                    parent = parent.parent
                if decl.type == "type_parameter" or parent is None or parent.type != "program":
                    continue
            elif imported is None or imported[1] == "*":
                continue
            ref = self._make_reference(
                target_name=name, kind="type_ref", line=child.start_point[0] + 1, source_name=scope_name
            )
            if binding is None:
                ref.update(binding_import_path=imported[0], binding_export=imported[1], binding_namespace="type")
            refs.append(ref)

    def _annotation_reference(self, node, source, refs, scope_name):
        """Retain the module identity of a named type used in a declaration."""
        name = self.node_text(node, source)
        if not name or name in _TS_BUILTIN_TYPES:
            return
        imported = getattr(self, "_member_imports", {}).get(name)
        if imported is not None:
            if imported[1] == "*" or self._lexical_binding(node, name, source, local_only=True, type_only=True):
                return
        # A bare alias (including the head of Box<T>) or a nested payload
        # must not resolve to an unrelated module by unique spelling alone.
        value = node.parent if node.parent.type == "generic_type" else node
        require_binding = value.parent.type == "type_alias_declaration" and value == value.parent.child_by_field_name(
            "value"
        )
        # A type parameter on an interface, alias or callback doesn't
        # introduce a JavaScript value scope. It still hides an import.
        ancestor = node.parent
        while ancestor is not None and ancestor.type != "program":
            if (
                ancestor.type == "default_type"
                or (
                    ancestor.type in {"property_signature", "method_signature", "call_signature", "construct_signature"}
                    and ancestor.parent.type == "object_type"
                )
                or (
                    ancestor.type in {"required_parameter", "optional_parameter"}
                    and ancestor.parent.type == "tuple_type"
                )
            ):
                require_binding = True
            params = ancestor.child_by_field_name("type_parameters")
            if params is not None:
                for param in params.named_children:
                    declared = param.child_by_field_name("name")
                    if declared is not None and self.node_text(declared, source) == name:
                        return
            ancestor = ancestor.parent
        if require_binding and imported is None and hasattr(self, "_binding_cache"):
            binding = self._lexical_binding(node, name, source, type_only=True)
            if binding is None:
                return
            parent = binding.declaration.parent
            if parent is not None and parent.type == "export_statement":
                parent = parent.parent
            if parent is None or parent.type != "program":
                return
        ref = self._make_reference(
            target_name=name, kind="type_ref", line=node.start_point[0] + 1, source_name=scope_name
        )
        if imported is not None:
            ref.update(binding_import_path=imported[0], binding_export=imported[1], binding_namespace="type")
        refs.append(ref)

    def _walk_type_node(self, node, source, refs, scope_name):
        """Collect type_ref edges from a TS type annotation / constraint / implements clause.

        Recurses into the nested type AST to emit one type_ref edge per
        user-defined type identifier, skipping primitives and known builtins.

        May be called either on a CONTAINER node (type_annotation, union_type, …)
        or directly on a type leaf (type_identifier, generic_type) — the
        self-node check at the top handles both cases.
        """
        # Handle being called directly on the type leaf itself
        ntype = node.type
        if ntype == "type_identifier":
            self._annotation_reference(node, source, refs, scope_name)
            return
        if ntype == "generic_type":
            name_part = node.child_by_field_name("name")
            # The inline-import pass owns these qualified types and binds
            # them to the original module. Keep walking their type arguments.
            if name_part and not (
                name_part.type == "nested_type_identifier"
                and source.startswith(b"import", name_part.start_byte)
                and name_part.text.startswith(b"$")
            ):
                self._annotation_reference(name_part, source, refs, scope_name)
            for sub in node.children:
                if sub.type in ("type_arguments", "type_annotation"):
                    self._walk_type_node(sub, source, refs, scope_name)
            return
        for child in node.children:
            ctype = child.type
            if ctype == "type_identifier":
                if ntype == "type_parameter" and child == node.child_by_field_name("name"):
                    # The parameter is declared here. Its constraint may still refer to another type.
                    continue
                self._annotation_reference(child, source, refs, scope_name)
            elif ctype == "generic_type":
                self._walk_type_node(child, source, refs, scope_name)
            elif ctype in {
                "property_signature",
                "method_signature",
                "call_signature",
                "construct_signature",
                "default_type",
            }:
                # Inline object members and generic defaults carry types but
                # their labels are not references. Preserve the enclosing owner.
                self._walk_type_node(child, source, refs, scope_name)
            elif ntype == "tuple_type" and ctype in {"required_parameter", "optional_parameter"}:
                type_ann = child.child_by_field_name("type")
                if type_ann is not None:
                    self._walk_type_node(type_ann, source, refs, scope_name)
            elif ctype == "formal_parameters":
                # Parameter list inside function_type / constructor_type.
                # Each parameter may carry a type_annotation; walk those.
                for param in child.children:
                    if param.type in (
                        "required_parameter",
                        "optional_parameter",
                        "rest_parameter",
                    ):
                        type_ann = param.child_by_field_name("type")
                        if type_ann is not None:
                            self._walk_type_node(type_ann, source, refs, scope_name)
            elif ctype in _TS_TYPE_CONTEXT_NODES:
                self._walk_type_node(child, source, refs, scope_name)

    def _extract_as_expression(self, node, source, refs, scope_name):
        """Handle a TypeScript ``as_expression`` (type assertion).

        ``value as TypeName`` — walk the value part normally for call/import
        edges and walk the type part with ``_walk_type_node`` for type_ref
        edges.  Handles chained assertions like ``fn() as unknown as Foo``
        because the outer value is itself an ``as_expression``, which hits
        this handler again recursively.
        """
        as_idx = next((i for i, c in enumerate(node.children) if c.type == "as"), -1)
        if as_idx > 0:
            # Value part — dispatch as if each child were encountered in _walk_refs
            for i in range(as_idx):
                vn = node.children[i]
                vtype = vn.type
                if vtype == "call_expression":
                    self._extract_call(vn, source, refs, scope_name)
                elif vtype == "new_expression":
                    self._extract_new(vn, source, refs, scope_name)
                elif vtype == "as_expression":
                    self._extract_as_expression(vn, source, refs, scope_name)
                else:
                    self._walk_refs(vn, source, refs, self._scope_name_for_child(vn, source, scope_name))
        if as_idx >= 0 and as_idx + 1 < len(node.children):
            # Type part — type_ref edges only
            self._walk_type_node(node.children[as_idx + 1], source, refs, scope_name)

    def _extract_satisfies_expression(self, node, source, refs, scope_name):
        """Handle a TypeScript ``satisfies_expression`` (TS 4.9+).

        ``value satisfies TypeName`` — walk the value part normally for
        call/import edges and walk the type part with ``_walk_type_node`` for
        type_ref edges.  The ``satisfies`` keyword is the separator.
        """
        sat_idx = next((i for i, c in enumerate(node.children) if c.type == "satisfies"), -1)
        if sat_idx > 0:
            for i in range(sat_idx):
                vn = node.children[i]
                vtype = vn.type
                if vtype == "call_expression":
                    self._extract_call(vn, source, refs, scope_name)
                elif vtype == "new_expression":
                    self._extract_new(vn, source, refs, scope_name)
                elif vtype == "as_expression":
                    self._extract_as_expression(vn, source, refs, scope_name)
                elif vtype == "satisfies_expression":
                    self._extract_satisfies_expression(vn, source, refs, scope_name)
                else:
                    self._walk_refs(vn, source, refs, self._scope_name_for_child(vn, source, scope_name))
        if sat_idx >= 0 and sat_idx + 1 < len(node.children):
            self._walk_type_node(node.children[sat_idx + 1], source, refs, scope_name)

    def _walk_refs(self, node, source, refs, scope_name):
        """Walk the AST collecting call/import/type references.

        Overrides the JS base to also emit type_ref edges from TS type
        annotations, implements clauses, and type parameter constraints.
        Mirrors js._walk_refs exactly for value nodes so that call-graph
        and import edges are not affected.
        """
        for child in node.children:
            ctype = child.type
            if (
                node.type == "type_alias_declaration"
                and child == node.child_by_field_name("value")
                and (ctype in {"type_identifier", "generic_type"} or ctype in _TS_TYPE_CONTEXT_NODES)
            ):
                declared = node.child_by_field_name("name")
                owner = self.node_text(declared, source) if declared is not None else scope_name
                self._walk_type_node(child, source, refs, owner)
            elif ctype in _TS_TYPE_CONTEXT_NODES:
                self._walk_type_node(child, source, refs, scope_name)
            elif ctype == "import_statement":
                self._extract_esm_import(child, source, refs, scope_name)
            elif ctype == "export_statement":
                self._extract_export_refs(child, source, refs, scope_name)
            elif ctype == "call_expression":
                self._extract_call(child, source, refs, scope_name)
            elif ctype == "new_expression":
                self._extract_new(child, source, refs, scope_name)
            elif ctype in ("jsx_self_closing_element", "jsx_opening_element"):
                self._extract_jsx_element_refs(child, source, refs, scope_name)
            elif ctype == "as_expression":
                self._extract_as_expression(child, source, refs, scope_name)
            elif ctype == "satisfies_expression":
                self._extract_satisfies_expression(child, source, refs, scope_name)
            elif ctype == "identifier" and node.type in ("arguments", "jsx_expression"):
                self._emit_argument_identifier_ref(child, source, refs, scope_name)
            elif ctype == "shorthand_property_identifier":
                self._emit_shorthand_property_ref(child, source, refs, scope_name)
            elif ctype == "decorator":
                # @Name → bare identifier; @Name() → call_expression; @ns.Name → member_expression
                for dec_child in child.children:
                    if dec_child.type == "identifier":
                        name = self.node_text(dec_child, source)
                        if name:
                            refs.append(
                                self._make_reference(
                                    target_name=name,
                                    kind="call",
                                    line=dec_child.start_point[0] + 1,
                                    source_name=self._call_scope(child, source),
                                )
                            )
                    elif dec_child.type == "call_expression":
                        self._extract_call(dec_child, source, refs, scope_name)
                    elif dec_child.type == "member_expression":
                        obj = dec_child.child_by_field_name("object")
                        if obj and obj.type == "identifier":
                            refs.append(
                                self._make_reference(
                                    target_name=self.node_text(obj, source),
                                    kind="call",
                                    line=obj.start_point[0] + 1,
                                    source_name=self._call_scope(child, source),
                                )
                            )
            elif ctype == "ambient_declaration":
                # declare module 'name' → emit import ref to the module name string.
                # declare global {} → no ref (name would be "global", skipped).
                for amb_child in child.children:
                    if amb_child.type == "module":
                        for mod_child in amb_child.children:
                            if mod_child.type == "string":
                                raw = self.node_text(mod_child, source)
                                name = raw.strip("'\"")
                                if name and name != "global":
                                    refs.append(
                                        self._make_reference(
                                            target_name=name,
                                            kind="import",
                                            line=mod_child.start_point[0] + 1,
                                            source_name=scope_name,
                                        )
                                    )
            else:
                self._walk_refs(child, source, refs, self._scope_name_for_child(child, source, scope_name))

    def _extract_class_members(self, body_node, source, symbols, class_name):
        """Override to handle TS-specific class members."""
        for child in body_node.children:
            if child.type in (
                "method_definition",
                "abstract_method_signature",
                "public_field_definition",
                "field_definition",
                "method_signature",
                "property_signature",
            ):
                name_node = child.child_by_field_name("name")
                if name_node is None:
                    continue
                name = self.node_text(name_node, source)
                qualified = f"{class_name}.{name}"

                # Determine visibility from access modifiers
                visibility = "public"
                for sub in child.children:
                    text = self.node_text(sub, source)
                    if text in ("private", "protected", "public"):
                        visibility = text
                        break

                if child.type in (
                    "method_definition",
                    "method_signature",
                    "abstract_method_signature",
                ):
                    sig = self._build_method_signature(child, source, name)
                    if child.type == "abstract_method_signature":
                        sig = "abstract " + sig
                    ret = child.child_by_field_name("return_type")
                    if ret:
                        ret_text = self.node_text(ret, source).lstrip(": ").lstrip(":")
                        sig += f": {ret_text}"

                    if child.type in {"method_signature", "abstract_method_signature"}:
                        sig += ";"

                    # Decorators
                    decorators = self._get_ts_decorators(child, source)
                    if decorators:
                        sig = "\n".join(decorators) + "\n" + sig

                    kind = "constructor" if name == "constructor" else "method"
                    symbols.append(
                        self._make_symbol(
                            name=name,
                            kind=kind,
                            line_start=child.start_point[0] + 1,
                            line_end=child.end_point[0] + 1,
                            qualified_name=qualified,
                            signature=sig,
                            docstring=self.get_docstring(child, source),
                            visibility=visibility,
                            parent_name=class_name,
                        )
                    )
                    # TypeScript constructor parameter properties:
                    # constructor(private db: Db, public name: string)
                    # → emit a property symbol for each access-modified param
                    if name == "constructor":
                        self._extract_constructor_param_properties(child, source, symbols, class_name)
                else:
                    type_ann = child.child_by_field_name("type")
                    sig = ("static " if "static" in self._collect_method_prefixes(child, source) else "") + name
                    if type_ann:
                        ta_text = self.node_text(type_ann, source).lstrip(": ").lstrip(":")
                        sig += f": {ta_text}"
                    symbols.append(
                        self._make_symbol(
                            name=name,
                            kind="property",
                            line_start=child.start_point[0] + 1,
                            line_end=child.end_point[0] + 1,
                            qualified_name=qualified,
                            signature=sig,
                            visibility=visibility,
                            parent_name=class_name,
                        )
                    )

    def _extract_constructor_param_properties(self, constructor_node, source, symbols, class_name):
        """Extract TypeScript constructor parameter properties.

        Handles patterns like:
            constructor(private db: Database, public readonly name: string)

        A `required_parameter` (or `optional_parameter`) with an
        `accessibility_modifier` child declares a class property, not just
        a local parameter.  Emit one property symbol per such parameter.
        """
        params = constructor_node.child_by_field_name("parameters")
        if params is None:
            return
        for param in params.children:
            if param.type not in ("required_parameter", "optional_parameter"):
                continue
            # Check for accessibility modifier (private / protected / public)
            has_modifier = any(c.type == "accessibility_modifier" for c in param.children)
            if not has_modifier:
                continue
            # The parameter name is the `identifier` or `pattern` field
            name_node = param.child_by_field_name("pattern")
            if name_node is None:
                name_node = next((c for c in param.children if c.type == "identifier"), None)
            if name_node is None:
                continue
            prop_name = self.node_text(name_node, source)
            type_ann = param.child_by_field_name("type")
            sig = prop_name
            if type_ann:
                sig += f": {self.node_text(type_ann, source)}"
            visibility = "public"
            for mod in param.children:
                if mod.type == "accessibility_modifier":
                    visibility = self.node_text(mod, source)
                    break
            qualified = f"{class_name}.{prop_name}"
            symbols.append(
                self._make_symbol(
                    name=prop_name,
                    kind="property",
                    line_start=param.start_point[0] + 1,
                    line_end=param.end_point[0] + 1,
                    qualified_name=qualified,
                    signature=sig,
                    visibility=visibility,
                    parent_name=class_name,
                )
            )
