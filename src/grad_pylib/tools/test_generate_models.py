import subprocess
import sys
from importlib import import_module
from pathlib import Path
from typing import Literal, get_type_hints

import pytest
from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKeyConstraint,
    Integer,
    MetaData,
    PrimaryKeyConstraint,
    String,
    Table,
    UniqueConstraint,
    create_engine,
)
from sqlacodegen.models import ColumnAttribute, Model, ModelClass, RelationshipAttribute, RelationshipType
from sqlacodegen.generators import DeclarativeGenerator

from grad_pylib.tools.generate_models import (
    _render_table_references,
    _render_view_references,
    generate_models,
    generator_with_non_autoincrement_primary_keys,
    mark_secondary_overlapping_relationships_viewonly,
    normalize_sql_server_system_constraint_names,
)

# Generation-only cases compile against the SQL Server dialect; creating the engine does not connect.
MSSQL_BIND = create_engine("mssql+pyodbc://")


def test_generate_models_writes_typed_table_references(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = f"sqlite:///{tmp_path / 'schema.db'}"
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE people (id INTEGER PRIMARY KEY)")
        connection.exec_driver_sql('CREATE VIEW active_people AS SELECT id AS "class", id AS "order-id" FROM people')
        connection.exec_driver_sql("CREATE TABLE keyless (value INTEGER)")
        connection.exec_driver_sql("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY)")
    engine.dispose()

    output = tmp_path / "generated" / "custom_models.py"
    generate_models(str(output), url)
    monkeypatch.syspath_prepend(str(tmp_path))
    tables = import_module("generated.tables")
    models = import_module("generated.custom_models")
    views = import_module("generated.views")

    assert tables.people is models.Person.__table__
    assert tables.active_people is models.t_active_people
    assert get_type_hints(tables) == {"people": Table, "active_people": Table, "keyless": Table}
    assert not hasattr(tables, "schema_migrations")
    assert views.ActivePeople.class_ is tables.active_people.c["class"]
    assert views.ActivePeople.order_id is tables.active_people.c["order-id"]
    assert not hasattr(views.ActivePeople, "__mapper__")
    assert not hasattr(views, "Keyless")
    assert not hasattr(views, "People")


def test_ty_checks_view_column_access(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package = tmp_path / "src" / "typed_preview"
    package.mkdir(parents=True)
    # Keep Ty from discovering the enclosing repository when --basetemp is inside it.
    (tmp_path / "ty.toml").touch()
    (package / "__init__.py").touch()
    (package / "tables.py").write_text(
        "from sqlalchemy import Column, Integer, MetaData, Numeric, String, Table\n"
        "department_enrollment_preview = Table('department_enrollment_preview', MetaData(),\n"
        "    Column('department_code', String, nullable=False), Column('amount', Numeric, nullable=False),\n"
        "    Column('count', Integer))\n"
    )
    monkeypatch.syspath_prepend(str(package.parent))
    view = import_module("typed_preview.tables").department_enrollment_preview
    (package / "views.py").write_text(_render_view_references([view]))
    namespace = import_module("typed_preview.views").DepartmentEnrollmentPreview
    assert namespace.amount is view.c.amount
    consumer = package.parent / "consumer.py"
    consumer.write_text(
        "from decimal import Decimal\n"
        "from typing import assert_type\n"
        "from sqlalchemy import Column\n"
        "from typed_preview.views import DepartmentEnrollmentPreview\n"
        "assert_type(DepartmentEnrollmentPreview.department_code, Column[str])\n"
        "assert_type(DepartmentEnrollmentPreview.count, Column[int | None])\n"
        "assert_type(DepartmentEnrollmentPreview.amount, Column[Decimal])\n"
    )
    command = ["ty", "check", "--python", sys.executable, "src"]
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr

    with consumer.open("a") as file:
        file.write("DepartmentEnrollmentPreview.department_cod\n")
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode != 0
    assert "has no attribute `department_cod`" in result.stdout + result.stderr


def test_colliding_view_names_preserve_all_outputs(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'schema.db'}"
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE people (id INTEGER PRIMARY KEY)")
        connection.exec_driver_sql("CREATE VIEW active_people AS SELECT id FROM people")
        connection.exec_driver_sql("CREATE VIEW active__people AS SELECT id FROM people")
    engine.dispose()
    outputs = [tmp_path / name for name in ("models.py", "tables.py", "views.py")]
    for output in outputs:
        output.write_text("existing")
    with pytest.raises(ValueError, match="ActivePeople"):
        generate_models(str(outputs[0]), url)
    assert all(output.read_text() == "existing" for output in outputs)


@pytest.mark.parametrize("filename", ["tables.py", "views.py", "__init__.py", "not-importable.py", "class.py", "models.txt"])
def test_invalid_model_paths_are_not_overwritten(tmp_path: Path, filename: str) -> None:
    output = tmp_path / filename
    output.write_text("existing")
    with pytest.raises(ValueError, match="output path"):
        generate_models(str(output), "sqlite://")
    assert output.read_text() == "existing"


def test_non_identifier_table_name_preserves_existing_outputs(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'schema.db'}"
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.exec_driver_sql('CREATE TABLE "order-items" (id INTEGER PRIMARY KEY)')
    engine.dispose()
    models, tables = tmp_path / "models.py", tmp_path / "tables.py"
    for path in (models, tables):
        path.write_text("existing")
    with pytest.raises(ValueError, match="order-items"):
        generate_models(str(models), url)
    assert models.read_text() == tables.read_text() == "existing"


def test_duplicate_table_export_across_schemas_is_rejected() -> None:
    metadata = MetaData()
    models = [Model(Table("items", metadata, schema=schema)) for schema in ("app", "audit")]
    for model in models:
        model.name = f"t_{model.table.schema}_items"
    with pytest.raises(ValueError, match="audit.items"):
        _render_table_references(models, "models")


@pytest.mark.parametrize("autoincrement", [False, "auto"])
def test_render_column_includes_autoincrement_false_for_single_integer_primary_key(
    autoincrement: Literal[False, "auto"],
) -> None:
    metadata = MetaData()
    table = Table(
        "example",
        metadata,
        Column("id", Integer, primary_key=True, autoincrement=autoincrement),
    )
    column = table.c.id
    generator_class = generator_with_non_autoincrement_primary_keys(DeclarativeGenerator)
    generator = generator_class(metadata, MSSQL_BIND, {"use_inflect", "nojoined", "nobidi"})

    assert generator.render_column(column, show_name=True, is_table=True) == (
        "Column('id', Integer, primary_key=True, autoincrement=False)"
    )


def test_render_column_skips_autoincrement_false_for_identity_primary_key() -> None:
    metadata = MetaData()
    table = Table(
        "example",
        metadata,
        Column("id", Integer, primary_key=True, autoincrement=True),
    )
    column = table.c.id
    generator_class = generator_with_non_autoincrement_primary_keys(DeclarativeGenerator)
    generator = generator_class(metadata, MSSQL_BIND, {"use_inflect", "nojoined", "nobidi"})

    assert generator.render_column(column, show_name=True, is_table=True) == (
        "Column('id', Integer, primary_key=True, autoincrement=True)"
    )


def test_normalize_sql_server_system_constraint_names_removes_generated_suffixes() -> None:
    metadata = MetaData()
    Table("parents", metadata, Column("id", Integer, primary_key=True))
    system_primary_key = Table(
        "system_primary_key",
        metadata,
        Column("id", Integer),
        PrimaryKeyConstraint("id", name="PK__system_p__3213E83F83C16480"),
    )
    children = Table(
        "children",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("parent_id", Integer),
        Column("sequence", Integer),
        ForeignKeyConstraint(["parent_id"], ["parents.id"], name="FK__children__parent__A1B2C3D4"),
        UniqueConstraint("parent_id", "sequence", name="UQ__children__paren__11223344"),
        CheckConstraint("sequence > 0", name="CK__children__seque__55667788"),
        CheckConstraint("id > 0", name="positive_child_id"),
    )

    normalize_sql_server_system_constraint_names(metadata)

    assert {constraint.name for constraint in children.constraints} == {None, "positive_child_id"}
    assert system_primary_key.primary_key.name is None


def test_mark_secondary_overlapping_relationships_viewonly_prefers_fuller_foreign_key() -> None:
    metadata = MetaData()
    students = Table("students", metadata, Column("pers_id", Integer, primary_key=True))
    graduations = Table(
        "graduations",
        metadata,
        Column("pers_id", Integer, primary_key=True),
        Column("seq", Integer, primary_key=True),
        ForeignKeyConstraint(["pers_id"], ["students.pers_id"]),
    )
    ok_statuses = Table(
        "ok_statuses",
        metadata,
        Column("pers_id", Integer, primary_key=True),
        Column("seq", Integer, primary_key=True),
        ForeignKeyConstraint(["pers_id"], ["students.pers_id"]),
        ForeignKeyConstraint(["pers_id", "seq"], ["graduations.pers_id", "graduations.seq"]),
    )

    student_model = ModelClass(students)
    student_model.name = "Student"
    graduation_model = ModelClass(graduations)
    graduation_model.name = "Graduation"
    ok_status_model = ModelClass(ok_statuses)
    ok_status_model.name = "OkStatus"

    pers_id_attr = ColumnAttribute(ok_status_model, ok_statuses.c.pers_id)
    pers_id_attr.name = "pers_id"
    seq_attr = ColumnAttribute(ok_status_model, ok_statuses.c.seq)
    seq_attr.name = "seq"

    student_relationship = RelationshipAttribute(
        type=RelationshipType.MANY_TO_ONE,
        source=ok_status_model,
        target=student_model,
        constraint=next(iter(ok_statuses.foreign_key_constraints)),
    )
    student_relationship.name = "per"

    graduation_relationship = RelationshipAttribute(
        type=RelationshipType.MANY_TO_ONE,
        source=ok_status_model,
        target=graduation_model,
        constraint=next(
            constraint
            for constraint in ok_statuses.foreign_key_constraints
            if len(constraint.columns) == 2
        ),
    )
    graduation_relationship.name = "graduation"

    ok_status_model.columns = [pers_id_attr, seq_attr]
    ok_status_model.relationships = [student_relationship, graduation_relationship]

    mark_secondary_overlapping_relationships_viewonly([student_model, graduation_model, ok_status_model])

    assert not getattr(graduation_relationship, "viewonly", False)
    assert getattr(student_relationship, "viewonly", False)


def test_mark_secondary_overlapping_relationships_viewonly_ignores_same_named_non_overlapping_columns() -> None:
    metadata = MetaData()
    departments = Table("departments", metadata, Column("unique_hash", String(50), primary_key=True))
    students = Table("students", metadata, Column("unique_hash", String(50), primary_key=True))
    enrollments = Table(
        "enrollments",
        metadata,
        Column("department_hash", String(50), primary_key=True),
        Column("student_hash", String(50), primary_key=True),
        ForeignKeyConstraint(["department_hash"], ["departments.unique_hash"]),
        ForeignKeyConstraint(["student_hash"], ["students.unique_hash"]),
    )

    department_model = ModelClass(departments)
    department_model.name = "Department"
    student_model = ModelClass(students)
    student_model.name = "Student"
    enrollment_model = ModelClass(enrollments)
    enrollment_model.name = "Enrollment"

    department_relationship = RelationshipAttribute(
        type=RelationshipType.MANY_TO_ONE,
        source=enrollment_model,
        target=department_model,
        constraint=next(
            constraint
            for constraint in enrollments.foreign_key_constraints
            if "department_hash" in constraint.column_keys
        ),
    )
    department_relationship.name = "department"

    student_relationship = RelationshipAttribute(
        type=RelationshipType.MANY_TO_ONE,
        source=enrollment_model,
        target=student_model,
        constraint=next(
            constraint
            for constraint in enrollments.foreign_key_constraints
            if "student_hash" in constraint.column_keys
        ),
    )
    student_relationship.name = "student"

    enrollment_model.relationships = [department_relationship, student_relationship]

    mark_secondary_overlapping_relationships_viewonly([department_model, student_model, enrollment_model])

    assert not getattr(department_relationship, "viewonly", False)
    assert not getattr(student_relationship, "viewonly", False)


def test_render_relationship_includes_viewonly_for_marked_relationship() -> None:
    metadata = MetaData()
    source_table = Table(
        "children",
        metadata,
        Column("parent_id", Integer, primary_key=True),
        ForeignKeyConstraint(["parent_id"], ["parents.id"]),
    )
    target_table = Table("parents", metadata, Column("id", Integer, primary_key=True))

    source_model = ModelClass(source_table)
    source_model.name = "Child"
    target_model = ModelClass(target_table)
    target_model.name = "Parent"

    relationship = RelationshipAttribute(
        type=RelationshipType.MANY_TO_ONE,
        source=source_model,
        target=target_model,
        constraint=next(iter(source_table.foreign_key_constraints)),
    )
    relationship.name = "parent"
    setattr(relationship, "viewonly", True)

    generator_class = generator_with_non_autoincrement_primary_keys(DeclarativeGenerator)
    generator = generator_class(metadata, MSSQL_BIND, {"use_inflect", "nojoined", "nobidi"})

    assert generator.render_relationship(relationship) == (
        "parent: Mapped['Parent'] = relationship('Parent', viewonly=True)"
    )