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
    def _from_names(statement):
        path = statement.child_by_field_name("module_name")
        for item in statement.children_by_field_name("name"):
            alias = item.child_by_field_name("alias")
            original = item.child_by_field_name("name") if alias is not None else item
            if path and original:
                local = alias if alias is not None else original
                yield local.text, (path.text.decode(), original.text.decode())

    def _direct_imports(self, body):
        return {
            name: target
            for statement in body.named_children
            if statement.type == "import_from_statement"
            for name, target in self._from_names(statement)
        }

    def function_import(self, scope, identifier):
        """None means no direct import. An empty tuple means the binding is uncertain."""
        if scope is None or scope.type != "function_definition":
            return None
        writes = self._bindings(scope).get(identifier.text, ())
        if not any(w.type == "import_from_statement" for w in writes):
            return None
        # A helper may be imported independently on several exit paths.
        # Require one identity across all writes and an import reaching this use.
        selected = None
        available = False
        for entry in writes:
            if entry.type != "import_from_statement":
                return ()
            if entry.id not in self._function_imports:
                self._function_imports[entry.id] = tuple(self._from_names(entry))
            for name, target in self._function_imports[entry.id]:
                if name == identifier.text:
                    if selected and selected != target:
                        return ()
                    selected = target
            if entry.end_byte <= identifier.start_byte:
                block = entry.parent
                if block.start_byte <= identifier.start_byte < block.end_byte or self._guarded_import(
                    entry, identifier
                ):
                    available = True
        return selected if available and selected else ()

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

    def _owner(self, call, via_super, comprehension_binds, source):
        node = call.parent
        while node is not None:
            if node.type == "class_definition":
                return None
            if node.type in _COMPREHENSIONS and (via_super or comprehension_binds(node, call, source, "self")):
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

    def module_function(self, identifier):
        writes = self._bindings(self.module).get(identifier.text, ())
        if len(writes) != 1 or self.competing_binding(identifier):
            return False
        node = writes[0]
        if node.parent != self.module:
            return False
        if node.type == "decorated_definition":
            node = node.child_by_field_name("definition")
        return node is not None and node.type == "function_definition"

    @staticmethod
    def _guarded_import(statement, use):
        """A lazy import followed by exit on every failure, before the use."""
        block = statement.parent
        guard = block.parent
        if (
            guard is None
            or guard.type != "try_statement"
            or guard.parent is None
            or guard.parent.type != "block"
            or not (guard.parent.start_byte <= use.start_byte < guard.parent.end_byte)
            or guard.child_by_field_name("body") != block
            or guard.end_byte > use.start_byte
        ):
            return False
        handlers = [n for n in guard.named_children if n.type != "comment" and n != block]
        if not handlers:
            return False
        for handler in handlers:
            if handler.type != "except_clause":
                return False
            suite = next((child for child in handler.named_children if child.type == "block"), None)
            statements = [n for n in suite.named_children if n.type != "comment"] if suite else []
            if not statements or statements[-1].type not in ("return_statement", "raise_statement"):
                return False
        return True

    def exported_member(self, attribute, scope=None):
        """Carry the written owner through a direct import or a module instance assignment."""
        root = attribute.child_by_field_name("object")
        member = attribute.child_by_field_name("attribute")
        bindings = self._bindings(scope or self.module)
        writes = bindings.get(root.text, ())
        if (root.text, member.text) in bindings:
            return ()
        if not writes:
            return None
        entry = writes[0]
        local_instance = scope is None and entry.type == "assignment"
        if entry.type != "import_from_statement" and not local_instance:
            return None
        if (scope is None and len(writes) != 1) or b"*" in bindings:
            return ()
        if scope is None:
            if self.competing_binding(root):
                return ()
            if local_instance:
                value = entry.child_by_field_name("right")
                if (
                    value is None
                    or value.type != "call"
                    or (entry.parent != self.module and entry.parent.parent != self.module)
                ):
                    return None
                imported = ("", root.text.decode())
            else:
                imported = self.from_imports.get(root.text)
        else:
            imported = self.function_import(scope, root)
        if not imported:
            return ()
        return imported[0], imported[1] + "." + member.text.decode()

    def lazy_module_member(self, attribute, scope, comprehension_binds, source):
        """Follow one direct local assignment from a literal import-and-return helper."""
        if scope.type != "function_definition":
            return None
        owner = scope.parent.parent if scope.parent.type == "decorated_definition" else scope.parent
        if owner != self.module:
            return None
        root = attribute.child_by_field_name("object")
        writes = self._bindings(scope).get(root.text, ())
        if len(writes) != 1 or writes[0].type != "assignment":
            return None
        assignment = writes[0]
        call = assignment.child_by_field_name("right")
        statement = assignment.parent if assignment.parent.type == "expression_statement" else assignment
        if (
            assignment.end_byte > root.start_byte
            or statement.parent != scope.child_by_field_name("body")
            or assignment.has_error
            or assignment.child_by_field_name("left") is None
            or assignment.child_by_field_name("left").type != "identifier"
            or call is None
            or call.type != "call"
        ):
            return None
        name = call.child_by_field_name("function")
        args = call.child_by_field_name("arguments")
        if name is None or name.type != "identifier" or args is None or args.named_child_count:
            return None
        if not self.module_function(name):
            return None
        params = scope.child_by_field_name("parameters")
        if params is None or any(self._parameter_name(p) == name.text for p in params.named_children):
            return None
        helper = self._bindings(self.module)[name.text][0]
        # Decorators and async defs change the value produced by calling the helper.
        if (
            helper.type != "function_definition"
            or helper.children[0].type == "async"
            or helper.has_error
            or helper.child_by_field_name("parameters") is None
            or helper.child_by_field_name("parameters").named_child_count
        ):
            return None
        body = helper.child_by_field_name("body").named_children
        if len(body) != 2 or body[0].type != "import_statement" or body[1].type != "return_statement":
            return None
        returned = body[1].named_children
        if len(returned) != 1 or returned[0].type != "identifier":
            return None
        # A comprehension hides the alias only when it binds the same name.
        parent = root.parent
        while parent is not None and parent != scope:
            if parent.type in ("class_definition", "lambda"):
                return ()
            if parent.type in _COMPREHENSIONS and comprehension_binds(parent, root, source, root.text.decode()):
                return ()
            parent = parent.parent
        member = attribute.child_by_field_name("attribute")
        return self._declared_binding(helper, returned[0].text, member)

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

    def _constructed_owner(self, function, member):
        """Recognize Class(...).method only for a plain, unshadowed local class."""
        if function.type != "identifier":
            return None
        name = function.text
        module = self._bindings(self.module)
        candidates = module.get(name, ())
        if len(candidates) != 1 or b"*" in module:
            return None
        owner = candidates[0]
        if (
            owner.type != "class_definition"
            or owner.parent != self.module
            or owner.end_byte > function.start_byte
            or owner.child_by_field_name("superclasses") is not None
        ):
            return None
        # Class decorators, inheritance and metaclasses were excluded above.
        # A custom constructor or lookup can still return a different object.
        bindings = self._bindings(owner)
        special = (b"__new__", b"__getattribute__")
        if any(key in bindings for key in special):
            return None
        writes = tuple((name, key) for key in (*special, member.text))
        if any(key in module for key in writes):
            return None
        scope = function.parent
        while scope != self.module and scope is not None:
            if scope.type in _COMPREHENSIONS or scope.type == "class_definition":
                return None
            if scope.type in _FUNCTIONS:
                params = scope.child_by_field_name("parameters")
                # Also exclude splat and destructured parameters conservatively.
                if params is not None and name in params.text:
                    return None
                local = self._bindings(scope)
                if name in local or any(key in local for key in writes):
                    return None
            scope = scope.parent
        return owner

    def target(self, attribute, comprehension_binds, source):
        receiver = attribute.child_by_field_name("object")
        member = attribute.child_by_field_name("attribute")
        if receiver is None or member is None:
            return None
        owner = None
        via_super = False
        if receiver.type == "call":
            function = receiver.child_by_field_name("function")
            args = receiver.child_by_field_name("arguments")
            if function is None or args is None:
                return None
            if function.text == b"super":
                via_super = True
                names = self._bindings(self.module)
                if args.named_child_count or b"super" in names or b"*" in names:
                    return None
            else:
                owner = self._constructed_owner(function, member)
                if owner is None:
                    return None
        elif receiver.type != "identifier" or receiver.text != b"self":
            return None
        if owner is None:
            owner = self._owner(attribute, via_super, comprehension_binds, source)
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
