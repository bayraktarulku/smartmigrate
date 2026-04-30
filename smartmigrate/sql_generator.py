"""
SQL Generator
=============

Converts DiffOps into executable SQL DDL statements.

Supports MySQL (default) and PostgreSQL dialects.  Pass ``dialect="postgresql"``
to get Postgres-flavoured SQL.

Each op produces a tuple ``(sql_up, sql_down)`` — the forward migration and
its rollback counterpart.  The SQL is intentionally raw (no ORM), making it
safe to run in any migration runner, psql, or mysql CLI.
"""

from __future__ import annotations

from typing import List, Tuple

from .models import DiffKind, DiffOp, SchemaDiff


# ─────────────────────────────────────────────────────
# Public API
# ─────────────────────────────────────────────────────

def generate_sql(
    diff: SchemaDiff,
    dialect: str = "mysql",
) -> List[Tuple[DiffOp, List[str], List[str]]]:
    """
    Return a list of ``(op, sql_up_statements, sql_down_statements)`` tuples
    for every DiffOp in the diff.

    Parameters
    ----------
    diff:
        Annotated SchemaDiff (run through ``safety.annotate()`` first).
    dialect:
        ``"mysql"`` or ``"postgresql"``.
    """
    results = []
    for op in diff.ops:
        up, down = _op_to_sql(op, dialect)
        results.append((op, up, down))
    return results


# ─────────────────────────────────────────────────────
# Dispatch
# ─────────────────────────────────────────────────────

def _op_to_sql(
    op: DiffOp, dialect: str
) -> Tuple[List[str], List[str]]:
    handlers = {
        DiffKind.ADD_TABLE:     _add_table,
        DiffKind.DROP_TABLE:    _drop_table,
        DiffKind.RENAME_TABLE:  _rename_table,
        DiffKind.ADD_COLUMN:    _add_column,
        DiffKind.DROP_COLUMN:   _drop_column,
        DiffKind.RENAME_COLUMN: _rename_column,
        DiffKind.MODIFY_COLUMN: _modify_column,
        DiffKind.ADD_INDEX:     _add_index,
        DiffKind.DROP_INDEX:    _drop_index,
        DiffKind.ADD_FK:        _add_fk,
        DiffKind.DROP_FK:       _drop_fk,
    }
    fn = handlers.get(op.kind)
    if fn is None:
        return [], []
    return fn(op, dialect)


# ─────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────

def _q(name: str, dialect: str) -> str:
    """Quote an identifier."""
    if dialect == "postgresql":
        return f'"{name}"'
    return f"`{name}`"


def _col_def(details: dict, col_name: str, dialect: str) -> str:
    """Build a minimal column definition from ADD_COLUMN details."""
    col_type   = details.get("type", "VARCHAR(255)")
    nullable   = details.get("nullable", True)
    server_def = details.get("server_default")
    default    = details.get("default")

    parts = [_q(col_name, dialect), col_type]
    if not nullable:
        parts.append("NOT NULL")
    else:
        parts.append("NULL")

    if server_def is not None:
        parts.append(f"DEFAULT {server_def}")
    elif default is not None:
        parts.append(f"DEFAULT '{default}'")

    return " ".join(parts)


# ─────────────────────────────────────────────────────
# Per-kind handlers
# ─────────────────────────────────────────────────────

def _add_table(op: DiffOp, dialect: str) -> Tuple[List[str], List[str]]:
    cols_info: List[dict] = op.details.get("column_definitions", [])
    if not cols_info:
        col_defs = [f"  {_q('id', dialect)} INT NOT NULL AUTO_INCREMENT PRIMARY KEY"]
        for col_name in op.details.get("columns", []):
            if col_name != "id":
                col_defs.append(f"  {_q(col_name, dialect)} TEXT NULL")
        body = ",\n".join(col_defs)
        up   = [f"CREATE TABLE {_q(op.table, dialect)} (\n{body}\n);"]
    else:
        col_defs = []
        for c in cols_info:
            col_defs.append("  " + _col_def(c, c["name"], dialect))
        body = ",\n".join(col_defs)
        up   = [f"CREATE TABLE {_q(op.table, dialect)} (\n{body}\n);"]

    down = [f"DROP TABLE IF EXISTS {_q(op.table, dialect)};"]
    return up, down


def _drop_table(op: DiffOp, dialect: str) -> Tuple[List[str], List[str]]:
    up   = [f"DROP TABLE IF EXISTS {_q(op.table, dialect)};"]
    down = [
        f"-- WARNING: Cannot auto-reverse DROP TABLE '{op.table}'.",
        f"-- Restore from backup or create manually.",
    ]
    return up, down


def _rename_table(op: DiffOp, dialect: str) -> Tuple[List[str], List[str]]:
    old = _q(op.old_name, dialect)
    new = _q(op.new_name, dialect)
    if dialect == "postgresql":
        up   = [f"ALTER TABLE {old} RENAME TO {new};"]
        down = [f"ALTER TABLE {new} RENAME TO {old};"]
    else:
        up   = [f"RENAME TABLE {old} TO {new};"]
        down = [f"RENAME TABLE {new} TO {old};"]
    return up, down


def _add_column(op: DiffOp, dialect: str) -> Tuple[List[str], List[str]]:
    tbl    = _q(op.table, dialect)
    col_d  = _col_def(op.details, op.column, dialect)
    up     = [f"ALTER TABLE {tbl} ADD COLUMN {col_d};"]
    down   = [f"ALTER TABLE {tbl} DROP COLUMN {_q(op.column, dialect)};"]
    return up, down


def _drop_column(op: DiffOp, dialect: str) -> Tuple[List[str], List[str]]:
    tbl  = _q(op.table, dialect)
    col  = _q(op.column, dialect)
    up   = [f"ALTER TABLE {tbl} DROP COLUMN {col};"]
    down = [
        f"-- WARNING: Cannot auto-reverse DROP COLUMN '{op.column}'.",
        f"-- Add the column back manually and restore data from backup.",
    ]
    return up, down


def _rename_column(op: DiffOp, dialect: str) -> Tuple[List[str], List[str]]:
    tbl = _q(op.table, dialect)
    old = _q(op.old_name, dialect)
    new = _q(op.new_name, dialect)

    col_type = op.details.get("type", "")

    if dialect == "postgresql":
        up   = [f"ALTER TABLE {tbl} RENAME COLUMN {old} TO {new};"]
        down = [f"ALTER TABLE {tbl} RENAME COLUMN {new} TO {old};"]
    else:
        # MySQL CHANGE COLUMN requires type re-declaration
        if col_type:
            up   = [f"ALTER TABLE {tbl} CHANGE COLUMN {old} {new} {col_type};"]
            down = [f"ALTER TABLE {tbl} CHANGE COLUMN {new} {old} {col_type};"]
        else:
            up   = [f"ALTER TABLE {tbl} RENAME COLUMN {old} TO {new};"]  # MySQL 8.0+
            down = [f"ALTER TABLE {tbl} RENAME COLUMN {new} TO {old};"]
    return up, down


def _modify_column(op: DiffOp, dialect: str) -> Tuple[List[str], List[str]]:
    tbl     = _q(op.table, dialect)
    col     = _q(op.column, dialect)
    changes = op.details.get("changes", {})

    up_parts  = []
    down_parts = []

    if "type" in changes:
        new_t = changes["type"]["to"]
        old_t = changes["type"]["from"]
        nullable_clause = " NULL" if op.details.get("nullable", True) else " NOT NULL"
        if dialect == "postgresql":
            up_parts.append(
                f"ALTER TABLE {tbl} ALTER COLUMN {col} TYPE {new_t} USING {col}::{new_t};"
            )
            down_parts.append(
                f"ALTER TABLE {tbl} ALTER COLUMN {col} TYPE {old_t} USING {col}::{old_t};"
            )
        else:
            up_parts.append(
                f"ALTER TABLE {tbl} MODIFY COLUMN {col} {new_t}{nullable_clause};"
            )
            down_parts.append(
                f"ALTER TABLE {tbl} MODIFY COLUMN {col} {old_t}{nullable_clause};"
            )

    if "nullable" in changes:
        new_null = changes["nullable"]["to"]
        old_null = changes["nullable"]["from"]
        constraint_new = "DROP NOT NULL" if new_null else "SET NOT NULL"
        constraint_old = "DROP NOT NULL" if old_null else "SET NOT NULL"
        if dialect == "postgresql":
            up_parts.append(f"ALTER TABLE {tbl} ALTER COLUMN {col} {constraint_new};")
            down_parts.append(f"ALTER TABLE {tbl} ALTER COLUMN {col} {constraint_old};")
        # MySQL handles this via MODIFY COLUMN above

    if not up_parts:
        up_parts   = [f"-- Modified column '{op.column}' in '{op.table}': {changes}"]
        down_parts = [f"-- Undo: '{op.column}' in '{op.table}': {changes}"]

    return up_parts, down_parts


def _add_index(op: DiffOp, dialect: str) -> Tuple[List[str], List[str]]:
    idx_name = op.details.get("index_name", f"idx_{op.table}")
    columns  = op.details.get("columns", [])
    unique   = "UNIQUE " if op.details.get("unique") else ""
    tbl      = _q(op.table, dialect)
    idx      = _q(idx_name, dialect)
    cols     = ", ".join(_q(c, dialect) for c in columns)

    up   = [f"CREATE {unique}INDEX {idx} ON {tbl} ({cols});"]
    down = [f"DROP INDEX {idx} ON {tbl};" if dialect == "mysql" else f"DROP INDEX {idx};"]
    return up, down


def _drop_index(op: DiffOp, dialect: str) -> Tuple[List[str], List[str]]:
    idx_name = op.details.get("index_name", "")
    tbl      = _q(op.table, dialect)
    idx      = _q(idx_name, dialect)
    columns  = op.details.get("columns", [])
    unique   = "UNIQUE " if op.details.get("unique") else ""
    cols     = ", ".join(_q(c, dialect) for c in columns)

    up   = [f"DROP INDEX {idx} ON {tbl};" if dialect == "mysql" else f"DROP INDEX {idx};"]
    down = [f"CREATE {unique}INDEX {idx} ON {tbl} ({cols});"]
    return up, down


def _add_fk(op: DiffOp, dialect: str) -> Tuple[List[str], List[str]]:
    tbl    = _q(op.table, dialect)
    fk_name = op.details.get("name", f"fk_{op.table}")
    local   = ", ".join(_q(c, dialect) for c in op.details.get("local_columns", []))
    ref_tbl = _q(op.details.get("referred_table", ""), dialect)
    ref_col = ", ".join(_q(c, dialect) for c in op.details.get("referred_columns", []))

    up   = [
        f"ALTER TABLE {tbl} "
        f"ADD CONSTRAINT {_q(fk_name, dialect)} "
        f"FOREIGN KEY ({local}) REFERENCES {ref_tbl} ({ref_col});"
    ]
    down = [f"ALTER TABLE {tbl} DROP FOREIGN KEY {_q(fk_name, dialect)};"]
    return up, down


def _drop_fk(op: DiffOp, dialect: str) -> Tuple[List[str], List[str]]:
    tbl    = _q(op.table, dialect)
    fk_name = op.details.get("name", "")
    up   = [f"ALTER TABLE {tbl} DROP FOREIGN KEY {_q(fk_name, dialect)};"]
    down = [f"-- Undo DROP FK '{fk_name}': recreate foreign key manually."]
    return up, down

