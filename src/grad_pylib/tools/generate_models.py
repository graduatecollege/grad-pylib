import argparse
import re
from collections.abc import Callable, Iterable
from importlib.metadata import entry_points
from itertools import combinations
from keyword import iskeyword
from pathlib import Path
from typing import Any, Protocol, cast
from unicodedata import normalize

from sqlalchemy import Column, Integer, Table, inspect
from sqlalchemy.engine import create_engine
from sqlalchemy.schema import MetaData, PrimaryKeyConstraint
from sqlacodegen.models import Model, ModelClass, RelationshipAttribute, RelationshipType

from grad_pylib.core.db import resolve_database_url
from grad_pylib.tools import ensure_cli_environment

_GENERATOR_OPTIONS = {"use_inflect", "nojoined"}
_DEFAULT_IGNORED_TABLES = {"schema_migrations"}
_DEFAULT_STRING_COLLATION = "SQL_Latin1_General_CP1_CI_AS"
_SQL_SERVER_SYSTEM_CONSTRAINT_NAME = re.compile(
    r"^(?:CK|DF|FK|PK|UQ)__.*__[0-9A-F]{8}(?:[0-9A-F]{8})?$",
    re.IGNORECASE,
)


class _ColumnRenderer(Protocol):
    def render_column(self, column: object, show_name: bool, is_table: bool = False) -> str:
        ...


class _RelationshipArgumentRenderer(Protocol):
    def render_relationship_arguments(self, relationship: RelationshipAttribute) -> dict[str, object]:
        ...


class _RelationshipGenerator(Protocol):
    def generate_models(self) -> list[Model]:
        ...


def default_generated_models_path() -> Path:
    return Path.cwd() / "src" / "data" / "generated" / "models.py"


def should_reflect_table(ignored_tables: set[str]) -> Callable[[str, MetaData], bool]:
    def include(table_name: str, _metadata: MetaData) -> bool:
        return table_name not in ignored_tables

    return include


def normalize_default_collations(metadata: MetaData, default_string_collation: str) -> None:
    tables = getattr(metadata, "tables", {})
    for table in tables.values():
        for column in table.columns:
            collation = getattr(column.type, "collation", None)
            if collation == default_string_collation:
                column.type.collation = None


def normalize_sql_server_system_constraint_names(metadata: MetaData) -> None:
    for table in metadata.tables.values():
        for constraint in table.constraints:
            if (
                    isinstance(constraint.name, str)
                    and _SQL_SERVER_SYSTEM_CONSTRAINT_NAME.fullmatch(constraint.name)
            ):
                constraint.name = None


def should_render_non_autoincrement_primary_key(column: object) -> bool:
    typed_column = cast(Column[object], column)
    primary_key = getattr(typed_column.table, "primary_key", None)
    identity = getattr(typed_column, "identity", None)
    autoincrement = getattr(typed_column, "autoincrement", None)
    column_type = getattr(typed_column, "type", None)

    return bool(
        typed_column.primary_key
        and isinstance(primary_key, PrimaryKeyConstraint)
        and len(primary_key.columns) == 1
        and isinstance(column_type, Integer)
        and identity is None
        # sqlacodegen already handles explicit autoincrement flags.
        and not isinstance(autoincrement, bool)
    )


def relationship_local_constraint_columns(relationship: RelationshipAttribute) -> frozenset[Column[object]]:
    if relationship.constraint is None:
        return frozenset()

    return frozenset(
        column
        for column in relationship.constraint.columns
        if getattr(column, "table", None) is relationship.source.table
    )


def mark_secondary_overlapping_relationships_viewonly(models: list[Model]) -> None:
    for model in models:
        if not isinstance(model, ModelClass):
            continue

        candidates: list[tuple[RelationshipAttribute, frozenset[Column[object]]]] = []
        for relationship in model.relationships:
            if relationship.type not in {RelationshipType.MANY_TO_ONE, RelationshipType.ONE_TO_ONE}:
                continue

            local_columns = relationship_local_constraint_columns(relationship)
            if local_columns:
                candidates.append((relationship, local_columns))

        kept_writable: list[frozenset[Column[object]]] = []
        for relationship, local_columns in sorted(
            candidates,
            key=lambda item: (
                -len(item[1]),
                item[0].target.table.fullname,
                item[0].name,
            ),
        ):
            if any(local_columns & writable_columns for writable_columns in kept_writable):
                setattr(relationship, "viewonly", True)
                continue

            kept_writable.append(local_columns)


def generator_with_non_autoincrement_primary_keys(generator_class: type) -> type:
    class GeneratorWithNonAutoincrementPrimaryKeys(generator_class):
        def generate_models(self) -> list[Model]:
            models = cast(_RelationshipGenerator, cast(Any, super())).generate_models()
            mark_secondary_overlapping_relationships_viewonly(
                models
            )
            self.generated_models = models
            return models

        def render_column(self, column: object, show_name: bool, is_table: bool = False) -> str:
            rendered = cast(_ColumnRenderer, cast(object, super())).render_column(column, show_name, is_table)
            if should_render_non_autoincrement_primary_key(column):
                return f"{rendered[:-1]}, autoincrement=False)"

            return rendered

        def render_relationship_arguments(self, relationship: RelationshipAttribute) -> dict[str, object]:
            kwargs = dict(
                cast(_RelationshipArgumentRenderer, cast(object, super())).render_relationship_arguments(
                    relationship
                )
            )
            if getattr(relationship, "viewonly", False):
                kwargs["viewonly"] = True

            return kwargs

    return GeneratorWithNonAutoincrementPrimaryKeys


def _is_importable_name(name: str) -> bool:
    return name.isidentifier() and not iskeyword(name) and normalize("NFKC", name) == name


def _render_table_references(models: list[Model], module: str) -> str:
    lines = [
        "# Generated by grad-pylib. Do not edit by hand.",
        "# Use this module when you want the values in a database row rather than a Python",
        "# model instance. For example, if the database has a users table, select(tables.users)",
        "# reads its columns; select(models.User) loads User objects that the session tracks.",
        "# Each name below matches a database table or view and points to its definition in",
        "# the generated model file. These are names for building SQL statements, not stored rows.",
        "",
        "from typing import cast as _cast",
        "",
        "from sqlalchemy import Table as _Table",
        "",
        f"from . import {module} as _models",
        "",
    ]
    names = {"_Table", "_cast", "_models"}
    for model in sorted(models, key=lambda model: model.table.fullname):
        name = model.table.name
        if not _is_importable_name(name) or name.startswith("__") or name in names:
            raise ValueError(f"Cannot export database object {model.table.fullname!r} as {name!r} in tables.py")
        names.add(name)
        ref = f"_models.{model.name}"
        if isinstance(model, ModelClass):
            ref = f"_cast(_Table, {ref}.__table__)"
        lines.append(f"{name}: _Table = {ref}")
    return "\n".join(lines) + "\n"


def _view_column_name(key: str) -> str:
    name = re.sub(r"\W", "_", normalize("NFKC", key))
    if not name.isidentifier() or name.startswith(("__", "_type_")):
        name = f"column_{name}"
    if iskeyword(name) or name in {"_tables", "_Column"}:
        name += "_"
    return name


def _render_view_references(views: Iterable[Table]) -> str:
    imports: set[str] = set()
    classes: list[str] = []
    names: set[str] = set()
    for view in sorted(views, key=lambda table: table.fullname):
        name = "".join(part[:1].upper() + part[1:] for part in view.name.split("_"))
        if not _is_importable_name(name) or name in names:
            raise ValueError(f"Cannot export database view {view.fullname!r} as {name!r} in views.py")
        names.add(name)
        namespace = f"_{name}Namespace"
        classes.extend(["", "", f"class {namespace}:", "    def __init__(self) -> None:"])
        attributes: set[str] = set()
        for column in view.columns:
            attribute = _view_column_name(column.key)
            if not _is_importable_name(attribute) or attribute in attributes:
                raise ValueError(f"Cannot export {view.fullname}.{column.key} as {attribute!r} in views.py")
            attributes.add(attribute)
            try:
                python_type = column.type.python_type
            except NotImplementedError:
                python_type = object
            module = python_type.__module__
            alias = f"_type_{module.replace('.', '_')}"
            imports.add(f"import {module} as {alias}")
            annotation = f"{alias}.{python_type.__qualname__}"
            if column.nullable:
                annotation += " | None"
            classes.append(f"        self.{attribute}: _Column[{annotation}] = _tables.{view.name}.c[{column.key!r}]")
        if not attributes:
            classes.append("        pass")
        classes.extend(["", "", f"{name} = {namespace}()"])

    header = [
        "# Generated by grad-pylib. Do not edit by hand.",
        "# A database view is a named SQL query whose results you can read like a table.",
        "# Use tables.py to select a whole view, or use this module to name individual columns.",
        "# For example, a user_summary view with an email column would let you write",
        "# select(UserSummary.email). That name points to the view's column, not an email value.",
        "# Unlike a dynamic column lookup, it lets your editor catch typos and show the",
        "# value type, including whether the database can return NULL.",
        "",
    ]
    if not classes:
        return "\n".join([*header, "# No reflected views.", ""])
    return "\n".join([
        *header,
        *sorted(imports), "", "from sqlalchemy import Column as _Column", "",
        "from . import tables as _tables", *classes, "",
    ])


def generate_models(
        output_path: str | None = None,
        database_url: str | None = None,
        bidirectional: bool = False,
        *,
        ignored_tables: set[str] | None = None,
        default_string_collation: str = _DEFAULT_STRING_COLLATION,
) -> None:
    target_path = Path(output_path) if output_path else default_generated_models_path()
    if (
        target_path.suffix != ".py"
        or not _is_importable_name(target_path.stem)
        or target_path.stem.casefold() in {"tables", "views", "__init__"}
    ):
        raise ValueError("Model output path must be an importable .py filename other than tables.py, views.py or __init__.py")
    tables_path = target_path.with_name("tables.py")
    views_path = target_path.with_name("views.py")
    for left, right in combinations((target_path, tables_path, views_path), 2):
        if left.resolve() == right.resolve() or (left.exists() and right.exists() and left.samefile(right)):
            raise ValueError(f"Model output paths {left} and {right} must be distinct files")
    target_path.parent.mkdir(parents=True, exist_ok=True)

    effective_database_url = database_url or resolve_database_url()
    effective_ignored_tables = ignored_tables or _DEFAULT_IGNORED_TABLES

    generators = entry_points(group="sqlacodegen.generators")
    generator_class = next(ep for ep in generators if ep.name == "declarative").load()
    generator_class = generator_with_non_autoincrement_primary_keys(generator_class)

    opts = _GENERATOR_OPTIONS.copy()
    if not bidirectional:
        opts.add("nobidi")
        print("bidirectional=False")
    else:
        print("bidirectional=True")

    engine = create_engine(effective_database_url)
    try:
        metadata = MetaData()
        generator = generator_class(metadata, engine, opts)
        metadata.reflect(engine, None, generator.views_supported, should_reflect_table(effective_ignored_tables))
        normalize_default_collations(metadata, default_string_collation)
        normalize_sql_server_system_constraint_names(metadata)
        view_names = set(inspect(engine).get_view_names()) if generator.views_supported else set()
        views_source = _render_view_references(table for table in metadata.tables.values() if table.key in view_names)
        model_source = generator.generate()
        tables_source = _render_table_references(generator.generated_models, target_path.stem)
        target_path.write_text(model_source, encoding="utf-8")
        tables_path.write_text(tables_source, encoding="utf-8")
        views_path.write_text(views_source, encoding="utf-8")
    finally:
        engine.dispose()



def main() -> None:
    ensure_cli_environment()
    parser = argparse.ArgumentParser(description="Generate SQLAlchemy models from a database.")
    parser.add_argument("--output-path", help="Path for generated models output.")
    parser.add_argument("--database-url", help="Database URL override.")
    parser.add_argument("--bidirectional", help="Generate bidirectional relationships.", action="store_true")
    args = parser.parse_args()
    generate_models(output_path=args.output_path, database_url=args.database_url, bidirectional=args.bidirectional)
