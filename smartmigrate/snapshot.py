"""
Schema Snapshot Engine
======================

Captures a SchemaSnapshot from two sources:

1. Model-based (preferred for development):
   Imports SQLAlchemy declarative model classes from a package and
   introspects Model.__table__ — no live DB required.

2. Live-DB-based (preferred for production drift detection):
   Uses sqlalchemy.inspect(engine) to reflect the actual database.

Usage
-----
    from smartmigrate.snapshot import snapshot_from_models, snapshot_from_url

    # Option A — introspect Python model classes
    snap = snapshot_from_models("app.models", version="dev")

    # Option B — reflect live DB
    from sqlalchemy import create_engine
    engine = create_engine("mysql+pymysql://...")
    snap = snapshot_from_db(engine, version="prod-2025-04-29")
"""

from __future__ import annotations

import importlib
import pkgutil
import sys
import types
from pathlib import Path
from typing import Dict, List, Optional
from unittest.mock import MagicMock

import sqlalchemy as sa

from .models import (
    ColumnIR,
    ForeignKeyIR,
    IndexIR,
    SchemaSnapshot,
    TableIR,
)

# ─────────────────────────────────────────────────────
# Offline stub logic
# ─────────────────────────────────────────────────────

# Native DB driver modules that may be unavailable (missing C libraries)
_NATIVE_DRIVER_STUBS = [
    "MySQLdb", "MySQLdb._mysql", "MySQLdb.connections",
    "MySQLdb.converters", "MySQLdb.cursors", "MySQLdb.times",
    "_mysql",
    "psycopg2", "psycopg2._psycopg", "psycopg2.extensions",
    "cx_Oracle",
    "pyodbc",
]


def _install_offline_stubs(workspace_root: str) -> None:
    """
    Pre-populate sys.modules with lightweight stubs so that SQLAlchemy
    model modules can be imported and introspected without a live database
    connection or native C-extension DB drivers.

    Three things are stubbed:

    1. Native DB drivers (MySQLdb etc.) — replaced with MagicMock so that
       ``import MySQLdb`` does not trigger a failed dlopen of the .so file.

    2. app.db.database — replaced with a real declarative_base() so
       that ``from app.db.database import Base`` gives models a genuine
       SQLAlchemy metaclass to inherit from.

    3. The root application package (app) — replaced with a lightweight
       types.ModuleType whose __path__ points at the real package
       directory, so submodule imports work but app/__init__.py is
       never executed (which would otherwise spin up the full application
       and try to connect to Redis, Celery, etc.).
    """
    from sqlalchemy.orm import declarative_base

    # 1. Stub native DB drivers
    for name in _NATIVE_DRIVER_STUBS:
        if name not in sys.modules:
            mock = MagicMock()
            mock.__name__ = name
            if name == "MySQLdb":
                mock.version_info = (1, 4, 6, "final", 0)
                mock.__version__ = "1.4.6"
            sys.modules[name] = mock

    # 2. Stub app.db.database with a real Base
    if "app.db.database" not in sys.modules:
        real_base = declarative_base()
        db_mod = types.ModuleType("app.db.database")
        db_mod.Base = real_base          # type: ignore[attr-defined]
        db_mod.engine = MagicMock()      # type: ignore[attr-defined]
        db_mod.SessionLocal = MagicMock()# type: ignore[attr-defined]
        db_mod.get_db = MagicMock()      # type: ignore[attr-defined]
        db_mod.init_db = MagicMock()     # type: ignore[attr-defined]
        sys.modules["app.db.database"] = db_mod

    # 3. Stub root app package (skip __init__.py)
    app_dir = Path(workspace_root) / "app"
    if app_dir.is_dir() and "app" not in sys.modules:
        proxy = types.ModuleType("app")
        proxy.__path__ = [str(app_dir)]   # type: ignore[attr-defined]
        proxy.__package__ = "app"
        proxy.__spec__ = None             # type: ignore[attr-defined]
        sys.modules["app"] = proxy


# ─────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────

def _normalise_type(col_type: sa.types.TypeEngine) -> str:
    """Return a canonical, uppercase string for a SQLAlchemy column type."""
    try:
        compiled = col_type.compile(dialect=sa.dialects.mysql.dialect())
    except Exception:
        compiled = str(col_type)
    return str(compiled).upper()


def _column_ir(col: sa.Column) -> ColumnIR:
    fk_target: Optional[str] = None
    if col.foreign_keys:
        fk = next(iter(col.foreign_keys))
        fk_target = str(fk.target_fullname)

    default_val = None
    if col.default and col.default.is_scalar:
        default_val = col.default.arg

    server_def = None
    if col.server_default:
        raw = getattr(col.server_default, "arg", col.server_default)
        server_def = str(raw)

    return ColumnIR(
        name=col.name,
        type=_normalise_type(col.type),
        nullable=col.nullable if col.nullable is not None else True,
        primary_key=col.primary_key,
        unique=col.unique or False,
        default=default_val,
        server_default=server_def,
        autoincrement=getattr(col, "autoincrement", False) is True,
        comment=col.comment,
        foreign_key=fk_target,
    )


def _index_ir(idx: sa.Index) -> IndexIR:
    cols = []
    for expr in idx.expressions:
        if hasattr(expr, "key"):
            cols.append(expr.key)
        elif hasattr(expr, "name"):
            cols.append(expr.name)
        else:
            cols.append(str(expr))
    return IndexIR(name=idx.name or "", columns=cols, unique=bool(idx.unique))


def _fk_ir(fkc: sa.ForeignKeyConstraint) -> ForeignKeyIR:
    return ForeignKeyIR(
        name=fkc.name,
        referred_table=fkc.referred_table.name if fkc.referred_table else "",
        referred_columns=[fk.column.name for fk in fkc.elements if fk.column is not None],
        local_columns=[fk.parent.name for fk in fkc.elements],
        on_delete=fkc.ondelete,
        on_update=fkc.onupdate,
    )


def _table_ir_from_sa_table(table: sa.Table) -> TableIR:
    columns = [_column_ir(c) for c in table.columns]

    indexes = []
    for idx in table.indexes:
        try:
            indexes.append(_index_ir(idx))
        except Exception:
            pass

    fks = []
    for constraint in table.constraints:
        if isinstance(constraint, sa.ForeignKeyConstraint):
            try:
                fks.append(_fk_ir(constraint))
            except Exception:
                pass

    return TableIR(
        name=table.name,
        columns=columns,
        indexes=indexes,
        foreign_keys=fks,
        db_schema=table.schema,
        comment=table.comment,
    )


# ─────────────────────────────────────────────────────
# Public API — Model-based snapshot
# ─────────────────────────────────────────────────────

def _iter_modules_in_package(package_name: str):
    """Yield (module_name, module) pairs for every submodule of package_name."""
    try:
        package = importlib.import_module(package_name)
    except Exception:
        return

    pkg_path = getattr(package, "__path__", [])

    yield package_name, package

    for _importer, mod_name, _is_pkg in pkgutil.walk_packages(
        path=list(pkg_path),
        prefix=package_name + ".",
        onerror=lambda _: None,
    ):
        try:
            mod = importlib.import_module(mod_name)
            yield mod_name, mod
        except Exception:
            continue


def _is_mapped_model(obj: object, module_name: str) -> bool:
    """Return True if obj is a concrete (non-abstract) SQLAlchemy mapped class
    whose __table__ was created in module_name (not just imported).
    """
    if not isinstance(obj, type):
        return False
    if vars(obj).get("__abstract__", False):
        return False
    tbl = getattr(obj, "__table__", None)
    if tbl is None or not isinstance(tbl, sa.Table):
        return False
    return getattr(obj, "__module__", "") == module_name


def snapshot_from_models(
    package: str,
    version: str = "dev",
    dialect: str = "mysql",
    workspace_root: Optional[str] = None,
) -> SchemaSnapshot:
    """
    Introspect all SQLAlchemy declarative models found in package and
    return a SchemaSnapshot.

    Works offline — no live database connection required.

    Parameters
    ----------
    package:
        Dotted Python package name, e.g. ``"app.models"``.
    version:
        Arbitrary version string attached to the snapshot.
    dialect:
        SQL dialect string for type compilation (default ``"mysql"``).
    workspace_root:
        Path of the project root to add to sys.path.
        Defaults to the current directory.
    """
    import os

    ws = workspace_root or os.getcwd()
    if ws not in sys.path:
        sys.path.insert(0, ws)

    _install_offline_stubs(ws)

    tables: Dict[str, TableIR] = {}
    seen_tables: set = set()

    for mod_name, module in _iter_modules_in_package(package):
        for attr_name, obj in vars(module).items():
            if not _is_mapped_model(obj, mod_name):
                continue
            sa_table: sa.Table = obj.__table__
            if sa_table.name in seen_tables:
                continue
            seen_tables.add(sa_table.name)
            tables[sa_table.name] = _table_ir_from_sa_table(sa_table)

    return SchemaSnapshot(
        version=version,
        dialect=dialect,
        source="model",
        tables=tables,
    )


# ─────────────────────────────────────────────────────
# Public API — Live-DB snapshot
# ─────────────────────────────────────────────────────

def _fix_db_url(url: str) -> str:
    """
    Rewrite a DB URL to use the best available pure-Python driver.

    ``mysql://``             -> ``mysql+pymysql://``
    ``mysql+mysqlclient://`` -> ``mysql+pymysql://``
    """
    import re as _re

    if "+pymysql" in url or "+aiomysql" in url:
        return url

    url = _re.sub(r"^mysql(\+mysqlclient)?://", "mysql+pymysql://", url)

    return url


def snapshot_from_url(
    db_url: str,
    version: str = "db",
    schema: Optional[str] = None,
) -> SchemaSnapshot:
    """
    Connect to a database via db_url, reflect its schema, and return a
    SchemaSnapshot.

    Parameters
    ----------
    db_url:
        Standard SQLAlchemy URL, e.g.
        ``"mysql://root:password@localhost:3306/mydb"``
    version:
        Version label attached to the snapshot (default ``"db"``).
    schema:
        Optional schema/database name to restrict reflection.
    """
    fixed_url = _fix_db_url(db_url)
    try:
        engine = sa.create_engine(fixed_url, pool_pre_ping=True)
        with engine.connect():
            pass
    except Exception as exc:
        raise ConnectionError(
            f"Cannot connect to database: {exc}\n\n"
            f"  URL tried: {fixed_url}\n\n"
            f"  Hints:\n"
            f"  - Check MYSQL_HOST, MYSQL_PORT, MYSQL_USER env vars\n"
            f"  - Or pass --db-url 'mysql://user:pass@host:port/dbname'\n"
            f"  - Make sure the database server is running and reachable"
        ) from exc
    return snapshot_from_db(engine, version=version, schema=schema)


def snapshot_from_db(
    engine: sa.Engine,
    version: str = "live",
    schema: Optional[str] = None,
) -> SchemaSnapshot:
    """
    Reflect the live database through sqlalchemy.inspect and return a
    SchemaSnapshot.

    Parameters
    ----------
    engine:
        A live sqlalchemy.Engine connected to the target database.
    version:
        Arbitrary version string attached to the snapshot.
    schema:
        Optional schema / database name to restrict reflection.
    """
    inspector = sa.inspect(engine)
    dialect_name = engine.dialect.name
    tables: Dict[str, TableIR] = {}

    for table_name in inspector.get_table_names(schema=schema):
        raw_cols = inspector.get_columns(table_name, schema=schema)
        raw_idxs = inspector.get_indexes(table_name, schema=schema)
        raw_fks  = inspector.get_foreign_keys(table_name, schema=schema)
        pk_cols  = set(inspector.get_pk_constraint(table_name, schema=schema).get("constrained_columns", []))

        columns: List[ColumnIR] = []
        for rc in raw_cols:
            columns.append(ColumnIR(
                name=rc["name"],
                type=str(rc["type"]).upper(),
                nullable=rc.get("nullable", True),
                primary_key=rc["name"] in pk_cols,
                unique=False,
                default=str(rc["default"]) if rc.get("default") is not None else None,
                server_default=None,
                autoincrement=rc.get("autoincrement", False),
                comment=rc.get("comment"),
            ))

        indexes: List[IndexIR] = []
        for ri in raw_idxs:
            indexes.append(IndexIR(
                name=ri["name"] or "",
                columns=ri.get("column_names", []),
                unique=ri.get("unique", False),
            ))

        fks: List[ForeignKeyIR] = []
        for rf in raw_fks:
            fks.append(ForeignKeyIR(
                name=rf.get("name"),
                referred_table=rf["referred_table"],
                referred_columns=rf["referred_columns"],
                local_columns=rf["constrained_columns"],
                on_delete=rf.get("options", {}).get("ondelete"),
                on_update=rf.get("options", {}).get("onupdate"),
            ))

        tables[table_name] = TableIR(
            name=table_name,
            columns=columns,
            indexes=indexes,
            foreign_keys=fks,
        )

    return SchemaSnapshot(
        version=version,
        dialect=dialect_name,
        source="live_db",
        tables=tables,
    )


# ─────────────────────────────────────────────────────
# Serialisation helpers
# ─────────────────────────────────────────────────────

def save_snapshot(snap: SchemaSnapshot, path: str) -> None:
    """Persist a snapshot to a JSON file."""
    try:
        data = snap.model_dump_json(indent=2)       # pydantic v2
    except AttributeError:
        data = snap.json(indent=2)                  # pydantic v1
    Path(path).write_text(data)


def load_snapshot(path: str) -> SchemaSnapshot:
    """Load a previously persisted snapshot from a JSON file."""
    text = Path(path).read_text()
    try:
        return SchemaSnapshot.model_validate_json(text)   # pydantic v2
    except AttributeError:
        return SchemaSnapshot.parse_raw(text)             # pydantic v1

