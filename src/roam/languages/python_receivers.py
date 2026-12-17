"""Resolve lexical Python bindings for instance methods and explicit imports."""

from __future__ import annotations

from collections import defaultdict

_FUNCTIONS = {"function_definition", "lambda"}
_COMPREHENSIONS = {"list_comprehension", "set_comprehension", "dictionary_comprehension", "generator_expression"}


class PythonMethodTargets:
    def __init__(self, module):
        self.module = module
        self._scope_bindings = {}
        self._instance_attributes = {}
        self._targets = {}
        self.from_imports = self._direct_imports(module)
        self._function_imports = {}

    @staticmethod
    def _direct_imports(body):
        imports = {}
        for statement in body.named_children:
            if statement.type != "import_from_statement":
                continue
            path = statement.child_by_field_name("module_name")
            for item in statement.children_by_field_name("name"):
                alias = item.child_by_field_name("alias")
                original = item.child_by_field_name("name") if alias is not None else item
                if path and original:
                    local = alias if alias is not None else original
                    imports[local.text] = (path.text.decode(), original.text.decode())
        return imports

    def function_import(self, scope, identifier):
        """None means no direct import. An empty tuple means the binding is uncertain."""
        if scope is None or scope.type != "function_definition":
            return None
        if scope.id not in self._function_imports:
            body = scope.child_by_field_name("body")
            self._function_imports[scope.id] = self._direct_imports(body) if body else {}
        imported = self._function_imports[scope.id].get(identifier.text)
        if imported is None:
            return None
        writes = self._bindings(scope).get(identifier.text, ())
        if len(writes) != 1 or writes[0].end_byte > identifier.start_byte:
            return ()
        return imported

    def competing_binding(self, identifier):
        """Check writes, including imports and loop targets, outside nested scopes."""
        name = identifier.text
        bindings = self._bindings(self.module)
        if len(bindings.get(name, ())) != 1 or b"*" in bindings:
            return True
        scope = identifier.parent
        in_function = False
        while scope is not None and scope != self.module:
            if scope.type in _FUNCTIONS:
                body = scope.child_by_field_name("body")
                if body is not None and body.start_byte <= identifier.start_byte < body.end_byte:
                    in_function = True
                    if name in self._bindings(scope):
                        return True
            elif scope.type == "class_definition" and not in_function and name in self._bindings(scope):
                return True
            scope = scope.parent
        return False

    @staticmethod
    def _parameter_name(parameter):
        if parameter.type == "identifier":
            return parameter.text
        name = parameter.child_by_field_name("name")
        if name is None and parameter.type == "typed_parameter" and parameter.named_children:
            name = parameter.named_children[0]
        return name.text if name is not None and name.type == "identifier" else None

    def _bindings(self, scope):
        """Index declarations and competing writes without crossing a Python scope."""
        if scope.id in self._scope_bindings:
            return self._scope_bindings[scope.id]
        found = defaultdict(list)
        body = scope if scope.type == "module" else scope.child_by_field_name("body")
        pending = list(body.named_children) if body is not None else []
        while pending:
            node = pending.pop()
            kind = node.type
            definition = node.child_by_field_name("definition") if kind == "decorated_definition" else node
            if definition is not None and definition.type in ("function_definition", "class_definition"):
                name = definition.child_by_field_name("name")
                if name is not None:
                    found[name.text].append(node)
                # Decorators and default arguments execute in the enclosing
                # scope. A named expression there can replace an import.
                body_node = definition.child_by_field_name("body")
                pending.extend(child for child in definition.named_children if child != body_node)
                if node != definition:
                    pending.extend(child for child in node.named_children if child != definition)
                continue
            if kind == "lambda":
                params = node.child_by_field_name("parameters")
                if params is not None:
                    pending.append(params)
                continue
            if kind in ("import_statement", "import_from_statement"):
                for item in node.children_by_field_name("name"):
                    alias = item.child_by_field_name("alias")
                    name = alias.text if alias is not None else item.text.split(b".")[0]
                    found[name].append(node)
                if any(c.type == "wildcard_import" for c in node.named_children):
                    found[b"*"].append(node)
                continue
            # Walk comprehensions for := writes in the enclosing scope.
            # Their for_in_clause targets stay local to the comprehension.
            if kind in ("assignment", "augmented_assignment", "for_statement"):
                target = node.child_by_field_name("left")
            elif kind in ("named_expression", "as_pattern"):
                target = node.child_by_field_name("name" if kind == "named_expression" else "alias")
            elif kind in ("global_statement", "nonlocal_statement", "delete_statement"):
                target = node
            elif kind == "case_clause" and node.named_children:
                # A capture in any branch gives the name a local binding.
                target = node.named_children[0]
            else:
                target = None
            if target is not None:
                targets = [target]
                while targets:
                    item = targets.pop()
                    if item.type == "identifier":
                        found[item.text].append(node)
                    elif item.type == "attribute":
                        obj = item.child_by_field_name("object")
                        attr = item.child_by_field_name("attribute")
                        if obj is not None and obj.type == "identifier" and attr is not None:
                            found[(obj.text, attr.text)].append(node)
                    elif item.type != "subscript":
                        targets.extend(item.named_children)
            pending.extend(node.named_children)
        self._scope_bindings[scope.id] = found
        return found

    def _instance_writes(self, owner):
        """A visible instance attribute can replace the class's non-data method descriptor."""
        if owner.id not in self._instance_attributes:
            attributes = set()
            body = owner.child_by_field_name("body")
            for declaration in body.named_children if body is not None else ():
                fn = (
                    declaration.child_by_field_name("definition")
                    if declaration.type == "decorated_definition"
                    else declaration
                )
                if fn is None or fn.type != "function_definition":
                    continue
                params = fn.child_by_field_name("parameters")
                if params is not None and params.named_children:
                    receiver = self._parameter_name(params.named_children[0])
                    for binding in self._bindings(fn):
                        if isinstance(binding, tuple) and binding[0] == receiver:
                            attributes.add(binding[1])
            self._instance_attributes[owner.id] = attributes
        return self._instance_attributes[owner.id]

    def _owner(self, call, via_super):
        node = call.parent
        while node is not None:
            if node.type == "class_definition" or node.type in _COMPREHENSIONS:
                return None
            if node.type in _FUNCTIONS:
                body = node.child_by_field_name("body")
                if body is None or not body.start_byte <= call.start_byte < body.end_byte:
                    return None
                params = node.child_by_field_name("parameters")
                names = [self._parameter_name(p) for p in params.named_children] if params else []
                binds = self._bindings(node)
                if b"self" in binds or (via_super and (b"super" in binds or b"super" in names)):
                    return None
                wrapper = node.parent
                body_block = wrapper.parent if wrapper.type == "decorated_definition" else wrapper
                owner = body_block.parent
                if owner is not None and owner.type == "class_definition":
                    if node.type == "function_definition" and wrapper == body_block and names[:1] == [b"self"]:
                        return owner
                    return None
                if via_super or b"self" in names:
                    return None
            node = node.parent
        return None

    def module_member(self, attribute, scope=None):
        """None leaves ordinary object dispatch alone. () blocks an ambiguous import."""
        root = attribute.child_by_field_name("object")
        writes = self._bindings(scope or self.module).get(root.text, ())
        if not any(node.type == "import_statement" for node in writes):
            return None
        # A visible module binding rules out matching an unrelated class
        # with the same spelling, even if a more local binding obscures it.
        if min(w.end_byte for w in writes) > root.start_byte:
            return ()
        if scope is not None:
            return self._declared_binding(scope, root.text, attribute.child_by_field_name("attribute")) or ()
        if self.competing_binding(root):
            return ()
        return self.imported_binding(attribute) or ()

    def imported_binding(self, base):
        """Resolve a declared module member or the base of a function-local class."""
        member = base.child_by_field_name("attribute")
        root = base.child_by_field_name("object") if member is not None else base
        if root is None or root.type != "identifier":
            return None
        name = root.text
        scope = base.parent
        while scope != self.module and scope is not None:
            if scope.type in _FUNCTIONS:
                params = scope.child_by_field_name("parameters")
                if params and any(self._parameter_name(p) == name for p in params.named_children):
                    return None
                writes = self._bindings(scope)
                if name in writes or (member is not None and (name, member.text) in writes):
                    return None
            scope = scope.parent
        return self._declared_binding(self.module, name, member)

    def _declared_binding(self, scope, name, member):
        bindings = self._bindings(scope)
        declarations = bindings.get(name, ())
        if not declarations or b"*" in bindings or (member is not None and (name, member.text) in bindings):
            return None
        statement = declarations[0]
        body = scope if scope == self.module else scope.child_by_field_name("body")
        # Two identical unconditional imports in one function declare the
        # same module. Keep conditional imports and other writes ambiguous.
        if len(declarations) > 1 and not (
            scope != self.module
            and member is not None
            and statement.type == "import_statement"
            and len(statement.children_by_field_name("name")) == 1
            and all(d.parent == body and d.text == statement.text for d in declarations)
        ):
            return None
        if statement.parent != body:
            return None
        if member is None and statement.type == "class_definition":
            return "", name.decode("utf-8")
        if statement.type in ("import_statement", "import_from_statement"):
            for item in statement.children_by_field_name("name"):
                alias = item.child_by_field_name("alias")
                imported = item.child_by_field_name("name") if alias is not None else item
                binding = alias.text if alias is not None else imported.text.split(b".")[0]
                if binding == name:
                    if statement.type == "import_statement" and member is not None:
                        module = imported.text if alias is not None else binding
                        return module.decode("utf-8"), member.text.decode("utf-8")
                    if statement.type == "import_from_statement" and member is None:
                        return statement.child_by_field_name("module_name").text.decode("utf-8"), imported.text.decode(
                            "utf-8"
                        )
        return None

    def _base(self, owner):
        # A single, directly named top-level base has a predictable lexical lookup.
        if owner.parent != self.module:
            return None
        bases = owner.child_by_field_name("superclasses")
        items = bases.named_children if bases is not None else []
        if len(items) != 1 or items[0].type != "identifier":
            return None
        bindings = self._bindings(self.module)
        candidates = bindings.get(items[0].text, ())
        if len(candidates) == 1 and b"*" not in bindings:
            base = candidates[0]
            if base.type == "class_definition" and base.parent == self.module and base.start_byte < owner.start_byte:
                return base
        return None

    def target(self, attribute):
        receiver = attribute.child_by_field_name("object")
        member = attribute.child_by_field_name("attribute")
        if receiver is None or member is None:
            return None
        via_super = receiver.type == "call"
        if via_super:
            function = receiver.child_by_field_name("function")
            args = receiver.child_by_field_name("arguments")
            if function is None or function.text != b"super" or args is None or args.named_child_count:
                return None
            names = self._bindings(self.module)
            if b"super" in names or b"*" in names:
                return None
        elif receiver.type != "identifier" or receiver.text != b"self":
            return None
        owner = self._owner(attribute, via_super)
        if owner is None:
            return None
        key = (owner.id, member.text, via_super)
        if key in self._targets:
            return self._targets[key]
        if via_super:
            owner = self._base(owner)
        line = None
        while owner is not None:
            if not via_super and member.text in self._instance_writes(owner):
                break
            definitions = self._bindings(owner).get(member.text)
            if definitions:
                node = definitions[0]
                if (
                    len(definitions) == 1
                    and node.type == "function_definition"
                    and node.parent == owner.child_by_field_name("body")
                ):
                    line = node.start_point.row + 1
                break
            owner = self._base(owner)
        self._targets[key] = line
        return line
