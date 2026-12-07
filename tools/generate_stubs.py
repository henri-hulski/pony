#!/usr/bin/env python3
"""Generate the ``pony-stubs`` ``.pyi`` files from an annotated Pony checkout.

The type annotations of the PonyORM ``type_annotations`` branch live inline in
the source. This script extracts them into stub files that can be used with
the unmodified upstream ``pony`` package::

    python tools/generate_stubs.py ../pony           # (re)write pony-stubs/
    python tools/generate_stubs.py ../pony --check   # fail if pony-stubs/ is stale

Rules the generator follows:

* Function and method bodies are replaced by ``...``. Default values keep their
  literal if they are "simple" (``None``, bools, ints, floats, strings and bytes, as
  recommended for stubs) and become ``...`` otherwise (containers, names, calls,
  long strings).
* Everything that carries a type annotation is kept as written: signatures,
  class and module variables, ``TypeAlias`` definitions (unquoted), ``TypeVar``
  and ``ParamSpec`` declarations, ``@overload`` signatures (the implementation
  is dropped), ``Protocol`` classes, decorators and ``__all__``.
* Attributes that are only declared as ``self.x: T = ...`` inside methods are
  hoisted into the class body.
* ``if TYPE_CHECKING:`` blocks are flattened and their ``else`` branches are
  dropped, because that is what type checkers see in the source as well.
* Names that have no annotation are not guessed. Module and class variables
  become ``Incomplete`` (i.e. ``Any``), unless the value is a literal or a call
  of a function in the same module with an explicit return annotation.
  Instance attributes that are only assigned in methods without annotation
  (and are not declared by a base class) are hoisted as ``Incomplete``, so they
  stay accessible. Annotate them in the source to get real types.
* Imports are kept only if they are used in the stub, re-exported with
  ``import x as x`` or listed in ``__all__``.
* Unannotated parameters and return types stay unannotated.
"""

from __future__ import annotations

import argparse
import ast
import copy
import dataclasses
import difflib
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

PACKAGE = "pony"
STUBS_DIR = "pony-stubs"
SOURCE_REVISION_FILE = "SOURCE_REVISION"

# Directories that are never part of the public API.
SKIPPED_DIRS = frozenset({"tests", "examples"})

TYPING_MODULES = frozenset({"typing", "typing_extensions"})
# Callables from typing(_extensions) whose results are type-level objects and
# have to be kept verbatim when assigned to a name.
TYPE_FORM_FACTORIES = frozenset(
    {"TypeVar", "ParamSpec", "TypeVarTuple", "NewType", "NamedTuple", "TypedDict"}
)
TYPE_VARIABLE_FACTORIES = frozenset({"TypeVar", "ParamSpec", "TypeVarTuple"})
# Subscripted forms whose arguments are values, not (quoted) types.
VALUE_SUBSCRIPTS = frozenset({"Literal", "Annotated"})

# Types of the literals that are kept as default values of parameters.
SIMPLE_DEFAULT_TYPES = frozenset({type(None), bool, int, float, str, bytes})
# Longer strings and bytes are replaced by ``...`` (flake8-pyi Y053).
MAX_DEFAULT_LITERAL_LENGTH = 50

INCOMPLETE = "Incomplete"
LITERAL_TYPES = {
    bool: "bool",
    int: "int",
    float: "float",
    complex: "complex",
    str: "str",
    bytes: "bytes",
}


class UnsupportedConstructError(Exception):
    """A source construct the generator does not know how to turn into a stub."""


def ellipsis() -> ast.Constant:
    return ast.Constant(value=...)


def ellipsis_stmt() -> ast.Expr:
    return ast.Expr(value=ellipsis())


def is_simple_default(node: ast.expr) -> bool:
    """Whether *node* is a "simple" default value that is kept in a stub.

    That is a literal ``None``, bool, int, float, str or bytes (also negated
    numbers like ``-1``). Strings and bytes must not be longer than
    ``MAX_DEFAULT_LITERAL_LENGTH``.
    """
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.USub)
        and isinstance(node.operand, ast.Constant)
    ):
        return type(node.operand.value) in {int, float}
    if not isinstance(node, ast.Constant):
        return False
    value = node.value
    if type(value) not in SIMPLE_DEFAULT_TYPES:
        return False
    return (
        not isinstance(value, str | bytes) or len(value) <= MAX_DEFAULT_LITERAL_LENGTH
    )


def stub_default(node: ast.expr) -> ast.expr:
    """The default value as it is written in the stub: simple literals or ``...``."""
    return copy.deepcopy(node) if is_simple_default(node) else ellipsis()


def dotted_name(node: ast.expr) -> str | None:
    """Return ``a.b.c`` for a (dotted) name expression, else ``None``."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def is_type_checking(test: ast.expr) -> bool:
    return dotted_name(test) in {"TYPE_CHECKING", "typing.TYPE_CHECKING"}


def is_negated_type_checking(test: ast.expr) -> bool:
    return (
        isinstance(test, ast.UnaryOp)
        and isinstance(test.op, ast.Not)
        and is_type_checking(test.operand)
    )


def is_version_or_platform_check(test: ast.expr) -> bool:
    """``sys.version_info`` / ``sys.platform`` tests are understood by checkers."""
    return any(
        dotted_name(node) in {"sys.version_info", "sys.platform"}
        for node in ast.walk(test)
        if isinstance(node, ast.Attribute)
    )


def decorator_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Call):
        node = node.func
    name = dotted_name(node)
    return None if name is None else name.rpartition(".")[2]


def has_decorator(node: ast.FunctionDef | ast.AsyncFunctionDef, name: str) -> bool:
    return any(decorator_name(dec) == name for dec in node.decorator_list)


def flatten(body: Iterable[ast.stmt]) -> Iterator[ast.stmt]:
    """Yield statements as type checkers see them in a stub.

    ``if TYPE_CHECKING:`` is always true, ``try`` blocks run their body. Version
    and platform checks are kept as they are.
    """
    for stmt in body:
        if isinstance(stmt, ast.If):
            if is_type_checking(stmt.test):
                yield from flatten(stmt.body)
                continue
            if is_negated_type_checking(stmt.test):
                yield from flatten(stmt.orelse)
                continue
        elif isinstance(stmt, ast.Try):
            yield from flatten(stmt.body)
            continue
        yield stmt


def is_docstring(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


# --------------------------------------------------------------------------
# Source model
# --------------------------------------------------------------------------


@dataclasses.dataclass
class ClassInfo:
    module: str
    name: str
    node: ast.ClassDef
    # Names bound in the class body (attributes, methods, nested classes).
    body_names: set[str]
    # ``self.x: T`` declarations found in methods, in source order.
    annotated_attrs: dict[str, ast.expr]
    # ``self.x = ...`` assignments without any declaration, in source order.
    inferred_attrs: list[str]


@dataclasses.dataclass
class ModuleInfo:
    name: str
    path: Path
    is_package: bool
    tree: ast.Module
    # Local name -> qualified name for every import in the module.
    imports: dict[str, str] = dataclasses.field(default_factory=dict)
    classes: dict[str, ClassInfo] = dataclasses.field(default_factory=dict)
    # Module level functions with an explicit return annotation.
    returns: dict[str, ast.expr] = dataclasses.field(default_factory=dict)
    # Names of TypeVar-like objects defined in the module.
    type_variables: set[str] = dataclasses.field(default_factory=set)
    # Modules that are star-imported.
    star_sources: list[str] = dataclasses.field(default_factory=list)
    # Imported names that other modules import from here (needs re-export).
    reexports: set[str] = dataclasses.field(default_factory=set)

    @property
    def package(self) -> str:
        return self.name if self.is_package else self.name.rpartition(".")[0]


def import_base(package: str, stmt: ast.ImportFrom) -> str:
    """Absolute module name an ``ImportFrom`` statement imports from."""
    base = stmt.module or ""
    if stmt.level:
        parts = package.split(".")
        parts = parts[: len(parts) - (stmt.level - 1)]
        base = ".".join([*parts, base] if base else parts)
    return base


def collect_imports(module: ModuleInfo) -> None:
    for stmt in flatten(module.tree.body):
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                local = alias.asname or alias.name.partition(".")[0]
                module.imports[local] = alias.name if alias.asname else local
        elif isinstance(stmt, ast.ImportFrom):
            base = import_base(module.package, stmt)
            for alias in stmt.names:
                if alias.name == "*":
                    module.star_sources.append(base)
                else:
                    module.imports[alias.asname or alias.name] = f"{base}.{alias.name}"


def resolve_typing_name(module: ModuleInfo, node: ast.expr) -> str | None:
    """Return ``X`` if *node* names ``typing.X`` / ``typing_extensions.X``."""
    name = dotted_name(node)
    if name is None:
        return None
    head, _, rest = name.partition(".")
    target = module.imports.get(head)
    if target is None:
        return None
    qualified = f"{target}.{rest}" if rest else target
    package, _, attr = qualified.rpartition(".")
    return attr if package in TYPING_MODULES else None


def target_names(target: ast.expr) -> Iterator[str]:
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, ast.Tuple | ast.List):
        for element in target.elts:
            yield from target_names(element)
    elif isinstance(target, ast.Starred):
        yield from target_names(target.value)


def body_names_of(body: Iterable[ast.stmt]) -> set[str]:
    names: set[str] = set()
    for stmt in flatten(body):
        if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names.add(stmt.name)
        elif isinstance(stmt, ast.AnnAssign):
            names.update(target_names(stmt.target))
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                names.update(target_names(target))
        elif isinstance(stmt, ast.If):
            names |= body_names_of(stmt.body) | body_names_of(stmt.orelse)
    return names


class _SelfAssignments(ast.NodeVisitor):
    """Find ``self.x`` stores in one method (without entering nested scopes)."""

    def __init__(self, self_name: str) -> None:
        self.self_name = self_name
        self.annotated: dict[str, ast.expr] = {}
        self.assigned: list[str] = []

    def _is_self_attr(self, node: ast.expr) -> bool:
        return (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == self.self_name
        )

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if self._is_self_attr(node.target):
            assert isinstance(node.target, ast.Attribute)
            self.annotated.setdefault(node.target.attr, node.annotation)
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.ctx, ast.Store) and self._is_self_attr(node):
            self.assigned.append(node.attr)
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        pass

    visit_AsyncFunctionDef = visit_FunctionDef  # type: ignore[assignment]
    visit_Lambda = visit_FunctionDef  # type: ignore[assignment]
    visit_ClassDef = visit_FunctionDef  # type: ignore[assignment]


def collect_class(module: ModuleInfo, node: ast.ClassDef) -> ClassInfo:
    info = ClassInfo(
        module=module.name,
        name=node.name,
        node=node,
        body_names=body_names_of(node.body),
        annotated_attrs={},
        inferred_attrs=[],
    )
    for stmt in flatten(node.body):
        if not isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if has_decorator(stmt, "staticmethod"):
            continue
        params = stmt.args.posonlyargs + stmt.args.args
        if not params:
            continue
        visitor = _SelfAssignments(params[0].arg)
        for child in stmt.body:
            visitor.visit(child)
        for name, annotation in visitor.annotated.items():
            info.annotated_attrs.setdefault(name, annotation)
        for name in visitor.assigned:
            if name not in info.inferred_attrs:
                info.inferred_attrs.append(name)
    info.inferred_attrs = [
        name
        for name in info.inferred_attrs
        if name not in info.annotated_attrs and name not in info.body_names
    ]
    return info


def analyze_module(module: ModuleInfo) -> None:
    collect_imports(module)
    for stmt in flatten(module.tree.body):
        if isinstance(stmt, ast.ClassDef):
            module.classes[stmt.name] = collect_class(module, stmt)
        elif isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef):
            if stmt.returns is not None:
                module.returns.setdefault(stmt.name, stmt.returns)
        elif isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call):
            if resolve_typing_name(module, stmt.value.func) in TYPE_VARIABLE_FACTORIES:
                for target in stmt.targets:
                    module.type_variables.update(target_names(target))


class Project:
    """All modules of the source tree plus class hierarchy lookups."""

    def __init__(self, modules: dict[str, ModuleInfo]) -> None:
        self.modules = modules
        self._declared: dict[int, set[str]] = {}
        self._hoisted: dict[int, list[str]] = {}

    def require_export(self, module: ModuleInfo, name: str, depth: int = 0) -> None:
        """Make sure *name* is importable from the stub of *module*.

        Stub files only export what they define or re-export explicitly, while
        the source modules import many names from each other.
        """
        if depth > 10 or name in body_names_of(module.tree.body):
            return
        if name in module.imports:
            module.reexports.add(name)
            origin, _, original = module.imports[name].rpartition(".")
            if origin in self.modules and f"{origin}.{original}" not in self.modules:
                self.require_export(self.modules[origin], original, depth + 1)
            return
        for source in module.star_sources:
            if source in self.modules:
                self.require_export(self.modules[source], name, depth + 1)

    def scan_imports(self, tree: ast.Module, package: str) -> None:
        """Record which names the given source file imports from stubbed modules."""
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            base = import_base(package, node)
            if base not in self.modules:
                continue
            for alias in node.names:
                if alias.name != "*" and f"{base}.{alias.name}" not in self.modules:
                    self.require_export(self.modules[base], alias.name)

    def resolve_class(
        self, module: ModuleInfo, node: ast.expr, depth: int = 0
    ) -> ClassInfo | None:
        """Resolve a base class expression to a class of the source tree."""
        if depth > 10:
            return None
        if isinstance(node, ast.Subscript):
            return self.resolve_class(module, node.value, depth + 1)
        if isinstance(node, ast.Attribute):
            # ``module.Class`` where ``module`` is an imported (sub)module.
            owner = dotted_name(node.value)
            origin = module.imports.get(owner) if owner else None
            if origin in self.modules:
                return self.resolve_class(
                    self.modules[origin], ast.Name(id=node.attr), depth + 1
                )
            return None
        if not isinstance(node, ast.Name):
            return None
        if node.id in module.classes:
            return module.classes[node.id]
        qualified = module.imports.get(node.id)
        if qualified is None:
            return None
        origin, _, name = qualified.rpartition(".")
        target = self.modules.get(origin)
        if target is None:
            return None
        return self.resolve_class(target, ast.Name(id=name), depth + 1)

    def bases(self, info: ClassInfo) -> list[ClassInfo]:
        module = self.modules[info.module]
        resolved = (self.resolve_class(module, base) for base in info.node.bases)
        return [cls for cls in resolved if cls is not None]

    def inherited_names(
        self, info: ClassInfo, seen: frozenset[int] = frozenset()
    ) -> set[str]:
        """Names declared by the base classes (including hoisted attributes)."""
        names: set[str] = set()
        for base in self.bases(info):
            if id(base) in seen:
                continue
            names |= self.declared_names(base, seen | {id(info)})
        return names

    def declared_names(
        self, info: ClassInfo, seen: frozenset[int] = frozenset()
    ) -> set[str]:
        key = id(info.node)
        if key not in self._declared:
            names = set(info.body_names) | set(info.annotated_attrs)
            names |= set(self.hoisted_inferred(info, seen))
            names |= self.inherited_names(info, seen)
            self._declared[key] = names
        return self._declared[key]

    def hoisted_inferred(
        self, info: ClassInfo, seen: frozenset[int] = frozenset()
    ) -> list[str]:
        """Unannotated instance attributes that no base class declares."""
        key = id(info.node)
        if key not in self._hoisted:
            inherited = self.inherited_names(info, seen | {id(info)})
            self._hoisted[key] = [
                name for name in info.inferred_attrs if name not in inherited
            ]
        return self._hoisted[key]


# --------------------------------------------------------------------------
# Stub construction
# --------------------------------------------------------------------------


def drop_redeclarations(body: list[ast.stmt]) -> list[ast.stmt]:
    """Keep only the last declaration of a variable (the one that wins at runtime)."""
    last: dict[str, int] = {}
    for index, stmt in enumerate(body):
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            last[stmt.target.id] = index
    return [
        stmt
        for index, stmt in enumerate(body)
        if not (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and last[stmt.target.id] != index
        )
    ]


def defined_names(*stmts: ast.stmt) -> set[str]:
    """Names bound by top level definitions among *stmts*."""
    names: set[str] = set()
    for stmt in stmts:
        if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names.add(stmt.name)
        elif isinstance(stmt, ast.AnnAssign | ast.Assign):
            targets = [stmt.target] if isinstance(stmt, ast.AnnAssign) else stmt.targets
            for target in targets:
                names.update(target_names(target))
    return names


class Unquote(ast.NodeTransformer):
    """Replace string forward references in a type expression by their code."""

    def visit_Subscript(self, node: ast.Subscript) -> ast.AST:
        if decorator_name(node.value) in VALUE_SUBSCRIPTS:
            return node
        return self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> ast.AST:
        if isinstance(node.value, str):
            try:
                parsed = ast.parse(f"({node.value.strip()})", mode="eval").body
            except SyntaxError:
                return node
            visited: ast.AST = self.visit(parsed)
            return visited
        return node


def unquote(node: ast.expr) -> ast.expr:
    result: ast.AST = Unquote().visit(copy.deepcopy(node))
    assert isinstance(result, ast.expr)
    return result


class StubBuilder:
    def __init__(self, project: Project, module: ModuleInfo) -> None:
        self.project = project
        self.module = module
        self.uses_incomplete = False

    # -- statements ------------------------------------------------------

    def build(self) -> ast.Module:
        body = self.transform_body(self.module.tree.body, scope=None)
        imports = [
            stmt for stmt in body if isinstance(stmt, ast.Import | ast.ImportFrom)
        ]
        rest = [
            stmt for stmt in body if not isinstance(stmt, ast.Import | ast.ImportFrom)
        ]
        stub = ast.Module(body=[*imports, *rest], type_ignores=[])
        prune_imports(stub, self.module.reexports)
        if self.uses_incomplete:
            stub.body.insert(0, incomplete_import())
        return stub

    def transform_body(
        self, body: Iterable[ast.stmt], scope: ClassInfo | None
    ) -> list[ast.stmt]:
        result: list[ast.stmt] = []
        overloaded: set[str] = set()
        all_names: list[str] | None = None
        for stmt in flatten(body):
            if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef):
                if has_decorator(stmt, "overload"):
                    overloaded.add(stmt.name)
                elif stmt.name in overloaded:
                    continue  # implementation of an overloaded function
                result.append(self.stub_function(stmt))
            elif isinstance(stmt, ast.ClassDef):
                result.append(self.stub_class(stmt))
            elif isinstance(stmt, ast.Import):
                result.append(copy.deepcopy(stmt))
            elif isinstance(stmt, ast.ImportFrom):
                if stmt.module != "__future__":
                    result.append(self.absolute_import(stmt))
            elif isinstance(stmt, ast.AnnAssign):
                result.extend(self.stub_ann_assign(stmt))
            elif isinstance(stmt, ast.Assign):
                if scope is None and any(
                    isinstance(t, ast.Name) and t.id == "__all__" for t in stmt.targets
                ):
                    all_names = list(ast.literal_eval(stmt.value))
                    result.append(all_assignment(all_names))
                else:
                    result.extend(self.stub_assign(stmt, scope))
            elif isinstance(stmt, ast.AugAssign):
                if (
                    scope is None
                    and isinstance(stmt.target, ast.Name)
                    and stmt.target.id == "__all__"
                    and all_names is not None
                ):
                    all_names.extend(ast.literal_eval(stmt.value))
                    result = [s for s in result if not is_all_assignment(s)]
                    result.append(all_assignment(all_names))
            elif isinstance(stmt, ast.If):
                if is_version_or_platform_check(stmt.test):
                    stub_if = copy.copy(stmt)
                    stub_if.body = self.transform_body(stmt.body, scope) or [
                        ellipsis_stmt()
                    ]
                    stub_if.orelse = self.transform_body(stmt.orelse, scope)
                    result.append(stub_if)
                elif scope is None:
                    # Runtime conditional: keep what it adds, but not
                    # redefinitions of names that are already defined above.
                    for inner in self.transform_body([*stmt.body, *stmt.orelse], scope):
                        names = defined_names(inner)
                        if names and names <= defined_names(*result):
                            continue
                        result.append(inner)
                else:
                    raise UnsupportedConstructError(
                        f"{self.module.path}:{stmt.lineno}: unsupported "
                        f"conditional {ast.unparse(stmt.test)!r}"
                    )
            elif isinstance(
                stmt, ast.Delete | ast.Expr | ast.Pass | ast.For | ast.While | ast.With
            ):
                continue  # runtime behaviour only
            else:
                raise UnsupportedConstructError(
                    f"{self.module.path}:{stmt.lineno}: unsupported "
                    f"statement {type(stmt).__name__}"
                )
        return drop_redeclarations(result)

    def absolute_import(self, stmt: ast.ImportFrom) -> ast.ImportFrom:
        """Relative imports do not resolve in the hyphenated ``pony-stubs`` dir."""
        stub = copy.deepcopy(stmt)
        stub.module = import_base(self.module.package, stmt)
        stub.level = 0
        return stub

    def stub_function(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> ast.FunctionDef | ast.AsyncFunctionDef:
        stub = copy.copy(node)
        stub.args = self.stub_arguments(node.args)
        stub.returns = None if node.returns is None else unquote(node.returns)
        stub.body = [ellipsis_stmt()]
        stub.decorator_list = list(node.decorator_list)
        stub.type_comment = None
        return stub

    def stub_arguments(self, args: ast.arguments) -> ast.arguments:
        stub = copy.copy(args)
        for field in ("posonlyargs", "args", "kwonlyargs"):
            setattr(stub, field, [self.stub_arg(arg) for arg in getattr(args, field)])
        stub.vararg = None if args.vararg is None else self.stub_arg(args.vararg)
        stub.kwarg = None if args.kwarg is None else self.stub_arg(args.kwarg)
        stub.defaults = [stub_default(d) for d in args.defaults]
        stub.kw_defaults = [
            None if d is None else stub_default(d) for d in args.kw_defaults
        ]
        return stub

    @staticmethod
    def stub_arg(arg: ast.arg) -> ast.arg:
        stub = copy.copy(arg)
        stub.annotation = None if arg.annotation is None else unquote(arg.annotation)
        stub.type_comment = None
        return stub

    def stub_class(self, node: ast.ClassDef) -> ast.ClassDef:
        info = self.module.classes.get(node.name)
        if info is None or info.node is not node:  # nested or redefined class
            info = collect_class(self.module, node)
        stub = copy.copy(node)
        stub.body = self.transform_body(node.body, scope=info)
        declared = {
            n.target.id
            for n in stub.body
            if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name)
        }
        for name, annotation in info.annotated_attrs.items():
            if name not in declared:
                stub.body.append(
                    ast.AnnAssign(
                        target=ast.Name(id=name),
                        annotation=unquote(annotation),
                        value=None,
                        simple=1,
                    )
                )
        for name in self.project.hoisted_inferred(info):
            stub.body.append(self.incomplete_declaration(name))
        stub.body = [s for s in stub.body if not is_docstring(s)] or [ellipsis_stmt()]
        stub.keywords = [copy.copy(kw) for kw in node.keywords]
        return stub

    def incomplete_declaration(self, name: str) -> ast.AnnAssign:
        self.uses_incomplete = True
        return ast.AnnAssign(
            target=ast.Name(id=name),
            annotation=ast.Name(id=INCOMPLETE),
            value=None,
            simple=1,
        )

    def stub_ann_assign(self, stmt: ast.AnnAssign) -> list[ast.stmt]:
        if not isinstance(stmt.target, ast.Name) or stmt.target.id == "__slots__":
            return []  # ``self.x: T = ...`` is hoisted by stub_class
        stub = copy.copy(stmt)
        annotation_name = decorator_name(stmt.annotation)
        if annotation_name == "TypeAlias" and stmt.value is not None:
            stub.annotation = copy.deepcopy(stmt.annotation)
            stub.value = unquote(stmt.value)
        elif annotation_name == "Final" and isinstance(stmt.annotation, ast.Name):
            stub.annotation = copy.deepcopy(stmt.annotation)  # keeps the literal type
        else:
            stub.annotation = unquote(stmt.annotation)
            stub.value = None
        return [stub]

    def stub_assign(self, stmt: ast.Assign, scope: ClassInfo | None) -> list[ast.stmt]:
        names = [n for target in stmt.targets for n in target_names(target)]
        names = [n for n in names if n not in {"__slots__", "__doc__", "__all__"}]
        if scope is not None:
            # Without an annotation the declaration of the base class applies.
            inherited = self.project.inherited_names(scope)
            names = [n for n in names if n not in inherited]
        if not names:
            return []
        value = stmt.value
        if isinstance(value, ast.Call):
            factory = resolve_typing_name(self.module, value.func)
            if factory in TYPE_FORM_FACTORIES:
                return [self.stub_type_form(stmt, value, factory)]
        if isinstance(value, ast.Name | ast.Attribute) and dotted_name(value):
            # An alias of another name; keep it as an alias.
            return [ast.Assign(targets=[ast.Name(id=n)], value=value) for n in names]
        annotation = self.annotation_for_value(value)
        return [
            ast.AnnAssign(
                target=ast.Name(id=name),
                annotation=annotation or self.incomplete_name(),
                value=None,
                simple=1,
            )
            for name in names
        ]

    def stub_type_form(
        self, stmt: ast.Assign, call: ast.Call, factory: str | None
    ) -> ast.Assign:
        stub_call = copy.copy(call)
        stub_call.keywords = [
            ast.keyword(
                arg=kw.arg,
                value=unquote(kw.value) if kw.arg == "bound" else kw.value,
            )
            for kw in call.keywords
        ]
        if factory in TYPE_VARIABLE_FACTORIES:
            stub_call.args = [
                unquote(arg) if i else arg for i, arg in enumerate(call.args)
            ]
        return ast.Assign(targets=stmt.targets, value=stub_call)

    def annotation_for_value(self, value: ast.expr) -> ast.expr | None:
        """Annotation derivable from *value* without guessing, else ``None``."""
        if isinstance(value, ast.UnaryOp) and isinstance(value.op, ast.USub | ast.UAdd):
            value = value.operand
        if isinstance(value, ast.Constant) and type(value.value) in LITERAL_TYPES:
            return ast.Name(id=LITERAL_TYPES[type(value.value)])
        if isinstance(value, ast.Call) and isinstance(value.func, ast.Name):
            if value.func.id in self.module.classes:
                cls = self.module.classes[value.func.id]
                if not any(isinstance(base, ast.Subscript) for base in cls.node.bases):
                    return ast.Name(id=value.func.id)  # not generic
            returns = self.module.returns.get(value.func.id)
            if returns is not None and not self.mentions_type_variable(returns):
                return unquote(returns)
        return None

    def mentions_type_variable(self, annotation: ast.expr) -> bool:
        names = {n.id for n in ast.walk(annotation) if isinstance(n, ast.Name)}
        for node in ast.walk(annotation):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                names |= set(re.findall(r"[A-Za-z_]\w*", node.value))
        return bool(names & self.module.type_variables)

    def incomplete_name(self) -> ast.Name:
        self.uses_incomplete = True
        return ast.Name(id=INCOMPLETE)


def incomplete_import() -> ast.ImportFrom:
    return ast.ImportFrom(
        module="_typeshed", names=[ast.alias(name=INCOMPLETE)], level=0
    )


def all_assignment(names: list[str]) -> ast.Assign:
    return ast.Assign(
        targets=[ast.Name(id="__all__")],
        value=ast.List(elts=[ast.Constant(value=n) for n in names]),
    )


def is_all_assignment(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Assign)
        and len(stmt.targets) == 1
        and isinstance(stmt.targets[0], ast.Name)
        and stmt.targets[0].id == "__all__"
    )


# --------------------------------------------------------------------------
# Import pruning
# --------------------------------------------------------------------------


def used_names(stub: ast.Module) -> set[str]:
    """Identifiers referenced by the stub outside of its import statements."""
    names: set[str] = set()
    for stmt in stub.body:
        if isinstance(stmt, ast.Import | ast.ImportFrom):
            continue
        for node in ast.walk(stmt):
            if isinstance(node, ast.Name):
                names.add(node.id)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                names.update(re.findall(r"[A-Za-z_]\w*", node.value))
    return names


def is_private_definition(stmt: ast.stmt) -> str | None:
    """Name of a private ``TypeAlias`` or ``Protocol`` defined by *stmt*."""
    if (
        isinstance(stmt, ast.AnnAssign)
        and isinstance(stmt.target, ast.Name)
        and decorator_name(stmt.annotation) == "TypeAlias"
    ):
        name = stmt.target.id
    elif isinstance(stmt, ast.ClassDef) and any(
        decorator_name(base) == "Protocol" for base in stmt.bases
    ):
        name = stmt.name
    else:
        return None
    return name if name.startswith("_") and not name.startswith("__") else None


def drop_unused_private(stubs: dict[str, ast.Module]) -> bool:
    """Remove private aliases and protocols that are only used in dropped bodies."""
    imported = {
        alias.name
        for stub in stubs.values()
        for stmt in stub.body
        if isinstance(stmt, ast.ImportFrom)
        for alias in stmt.names
    }
    changed = False
    for stub in stubs.values():
        counts = Counter(
            node.id
            for stmt in stub.body
            if not isinstance(stmt, ast.Import | ast.ImportFrom)
            for node in ast.walk(stmt)
            if isinstance(node, ast.Name)
        )
        for stmt in list(stub.body):
            name = is_private_definition(stmt)
            if name is None or name in imported:
                continue
            # A type alias names itself once (the assignment target).
            if counts[name] != (1 if isinstance(stmt, ast.AnnAssign) else 0):
                continue
            others = ast.Module(
                body=[s for s in stub.body if s is not stmt], type_ignores=[]
            )
            if name not in used_names(others):  # also looks into strings
                stub.body.remove(stmt)
                changed = True
    return changed


def prune_imports(stub: ast.Module, reexports: set[str]) -> None:
    used = used_names(stub)
    renamed: list[ast.stmt] = []

    def keep_alias(stmt: ast.Import | ast.ImportFrom, alias: ast.alias) -> bool:
        if alias.name == "*":
            return True
        if alias.asname is not None and alias.asname == alias.name:
            return True  # explicit re-export
        bound = alias.asname or alias.name.partition(".")[0]
        if bound in reexports:
            if alias.asname is None and "." not in alias.name:
                alias.asname = alias.name  # ``x as x`` re-exports ``x``
            elif alias.asname is not None:
                # ``import x as y`` is private, so expose ``y`` as an alias.
                alias.asname = f"_{bound}"
                renamed.append(
                    ast.Assign(
                        targets=[ast.Name(id=bound)], value=ast.Name(id=alias.asname)
                    )
                )
            return True
        return bound in used

    body: list[ast.stmt] = []
    seen: set[str] = set()
    for stmt in stub.body:
        if isinstance(stmt, ast.Import | ast.ImportFrom):
            stmt.names = [a for a in stmt.names if keep_alias(stmt, a)]
            if not stmt.names:
                continue
            key = ast.dump(stmt)
            if key in seen:
                continue
            seen.add(key)
        body.append(stmt)
    last_import = max(
        (
            i
            for i, stmt in enumerate(body)
            if isinstance(stmt, ast.Import | ast.ImportFrom)
        ),
        default=-1,
    )
    stub.body = [*body[: last_import + 1], *renamed, *body[last_import + 1 :]]


# --------------------------------------------------------------------------
# Driver
# --------------------------------------------------------------------------


def module_name_of(root: Path, path: Path) -> tuple[str, bool]:
    parts = list(path.relative_to(root).with_suffix("").parts)
    is_package = parts[-1] == "__init__"
    if is_package:
        parts.pop()
    return ".".join(parts), is_package


def excluded_paths(root: Path) -> list[Path]:
    """Paths excluded from pyright in the source tree's ``pyproject.toml``."""
    with (root / "pyproject.toml").open("rb") as file:
        config = tomllib.load(file)
    patterns = config.get("tool", {}).get("pyright", {}).get("exclude", [])
    return [root / pattern for pattern in patterns]


def is_excluded(path: Path, excluded: list[Path]) -> bool:
    return any(path == e or e in path.parents for e in excluded)


def load_project(root: Path) -> Project:
    excluded = excluded_paths(root)
    modules: dict[str, ModuleInfo] = {}
    others: list[tuple[ast.Module, str]] = []
    for path in sorted((root / PACKAGE).rglob("*.py")):
        relative = path.relative_to(root)
        name, is_package = module_name_of(root, path)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(relative))
        if SKIPPED_DIRS & set(relative.parts) or is_excluded(path, excluded):
            package = name if is_package else name.rpartition(".")[0]
            others.append((tree, package))
            continue
        module = ModuleInfo(name=name, path=relative, is_package=is_package, tree=tree)
        analyze_module(module)
        modules[name] = module
    project = Project(modules)
    for module in modules.values():
        project.scan_imports(module.tree, module.package)
    for tree, package in others:
        project.scan_imports(tree, package)
    return project


def stub_path(output: Path, module: ModuleInfo) -> Path:
    parts = module.name.split(".")[1:]  # drop the package; ``output`` is pony-stubs
    if module.is_package:
        return output.joinpath(*parts, "__init__.pyi")
    return output.joinpath(*parts[:-1], f"{parts[-1]}.pyi")


def incomplete_names(body: list[ast.stmt], prefix: str = "") -> list[str]:
    """Qualified names declared as ``Incomplete`` in a stub body."""
    names: list[str] = []
    for stmt in body:
        if isinstance(stmt, ast.ClassDef):
            names += incomplete_names(stmt.body, f"{prefix}{stmt.name}.")
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and isinstance(stmt.annotation, ast.Name)
            and stmt.annotation.id == INCOMPLETE
        ):
            names.append(prefix + stmt.target.id)
        elif isinstance(stmt, ast.If):
            names += incomplete_names(stmt.body, prefix)
            names += incomplete_names(stmt.orelse, prefix)
    return names


def unparse(stub: ast.Module) -> str:
    ast.fix_missing_locations(stub)
    source = ast.unparse(stub)
    # An empty module (a package without code) becomes an empty file.
    return source + "\n" if source else ""


RUFF_CONFIG = """\
target-version = "py311"

[lint]
select = ["E", "F", "W", "I", "TC", "UP", "RUF", "PYI"]
ignore = ["E501"]
future-annotations = true

[lint.isort]
extra-standard-library = ["typing_extensions"]
known-first-party = ["pony"]

[lint.per-file-ignores]
"__init__.pyi" = ["F403"]
"""


def run_ruff(directory: Path) -> None:
    """Sort imports and format the generated stubs (independent of the project config)."""
    config = directory.parent / "ruff.toml"
    config.write_text(RUFF_CONFIG, encoding="utf-8")
    base = [sys.executable, "-m", "ruff"]
    for command in (
        ["check", "--fix", "--unsafe-fixes", "--quiet"],
        ["format", "--quiet"],
    ):
        subprocess.run(
            [*base, *command, "--config", str(config), str(directory)], check=True
        )
    config.unlink()


def git_output(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=False
    )
    return result.stdout.strip()


def source_revision(root: Path) -> str:
    commit = git_output(root, "rev-parse", "HEAD")
    branch = git_output(root, "rev-parse", "--abbrev-ref", "HEAD")
    if not commit:
        return "unknown\n"
    version = re.search(
        r'^__version__ = "([^"]+)"',
        (root / PACKAGE / "__init__.py").read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    lines = [f"commit: {commit}", f"branch: {branch}"]
    if version:
        lines.append(f"pony version: {version.group(1)}")
    return "\n".join(lines) + "\n"


def generate(source: Path, destination: Path) -> dict[str, list[str]]:
    """Write the complete stub package (``destination`` is ``pony-stubs``).

    Returns the names that stayed ``Incomplete``, per module.
    """
    project = load_project(source)
    stubs = {
        name: StubBuilder(project, module).build()
        for name, module in project.modules.items()
    }
    while drop_unused_private(stubs):
        for name, stub in stubs.items():
            prune_imports(stub, project.modules[name].reexports)
    destination.mkdir(parents=True)
    incomplete: dict[str, list[str]] = {}
    for name, stub in stubs.items():
        module = project.modules[name]
        path = stub_path(destination, module)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(unparse(stub), encoding="utf-8")
        if names := incomplete_names(stub.body):
            incomplete[name] = names
    run_ruff(destination)
    return incomplete


def tree_files(directory: Path) -> dict[str, str]:
    return {
        str(path.relative_to(directory)): path.read_text(encoding="utf-8")
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def report(incomplete: dict[str, list[str]]) -> None:
    total = sum(len(names) for names in incomplete.values())
    print(
        f"{total} names have no annotation in the source and are declared Incomplete:"
    )
    for module, names in incomplete.items():
        print(f"  {module}: {', '.join(names)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("source", type=Path, help="checkout of the annotated Pony tree")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="repository root of the stub package (default: this repository)",
    )
    parser.add_argument(
        "--check", action="store_true", help="only verify that the stubs are up to date"
    )
    parser.add_argument(
        "--report",
        action="store_true",
        help="list the names that have no annotation in the source (and so are Any)",
    )
    args = parser.parse_args(argv)

    source: Path = args.source.resolve()
    output: Path = args.output.resolve()
    stubs = output / STUBS_DIR
    revision_file = output / SOURCE_REVISION_FILE
    revision = source_revision(source)

    with tempfile.TemporaryDirectory() as tmp:
        fresh = Path(tmp) / STUBS_DIR
        incomplete = generate(source, fresh)
        if args.report:
            report(incomplete)

        if args.check:
            current = tree_files(stubs) if stubs.exists() else {}
            expected = tree_files(fresh)
            if current == expected:
                print(f"{STUBS_DIR} is up to date.")
                return 0
            for name in sorted(current.keys() | expected.keys()):
                diff = difflib.unified_diff(
                    current.get(name, "").splitlines(),
                    expected.get(name, "").splitlines(),
                    f"a/{STUBS_DIR}/{name}",
                    f"b/{STUBS_DIR}/{name}",
                    lineterm="",
                )
                print("\n".join(list(diff)[:40]))
            print(f"{STUBS_DIR} is out of date; run tools/generate_stubs.py.")
            return 1

        if stubs.exists():
            shutil.rmtree(stubs)
        shutil.copytree(fresh, stubs)
    revision_file.write_text(revision, encoding="utf-8")
    print(f"Wrote {len(tree_files(stubs))} files to {stubs}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
