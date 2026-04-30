"""
Schema Differ
=============

Compares two SchemaSnapshots and produces a SchemaDiff — a list of DiffOps
that transform the *old* snapshot into the *new* snapshot.

Pipeline
--------
1. Detect added / dropped tables
2. Run RenameDetector on the orphaned sets -> promote to RENAME_TABLE
3. For surviving tables (same name, or renamed), diff columns and indexes
4. Run RenameDetector on orphaned columns -> promote to RENAME_COLUMN
5. Return a SchemaDiff (ops are un-ordered at this point; the safety
   engine and planner add ordering later)
"""

from __future__ import annotations

from typing import Dict, List, Set, Tuple

from .models import (
    ColumnIR,
    DiffKind,
    DiffOp,
    SchemaDiff,
    SchemaSnapshot,
    TableIR,
)
from .rename_detector import detect_column_renames, detect_table_renames


# ─────────────────────────────────────────────────────
# Public entry-point
# ─────────────────────────────────────────────────────

def diff_snapshots(
    old: SchemaSnapshot,
    new: SchemaSnapshot,
    detect_renames: bool = True,
) -> SchemaDiff:
    """
    Compare *old* SchemaSnapshot to *new* SchemaSnapshot and return a
    SchemaDiff with all detected changes.

    Parameters
    ----------
    old:
        Baseline snapshot (current production state, or last saved snapshot).
    new:
        Target snapshot (new model definitions or live DB state).
    detect_renames:
        If True, run the rename detection engine to avoid spurious
        DROP/CREATE pairs.
    """
    ops: List[DiffOp] = []

    old_tables: Dict[str, TableIR] = old.tables
    new_tables: Dict[str, TableIR] = new.tables

    dropped_names: Set[str] = set(old_tables) - set(new_tables)
    added_names:   Set[str] = set(new_tables) - set(old_tables)
    common_names:  Set[str] = set(old_tables) & set(new_tables)

    # ── Step 1: Table renames ────────────────────────
    rename_map: Dict[str, str] = {}   # old_name -> new_name

    if detect_renames and dropped_names and added_names:
        dropped_tbl_map = {n: old_tables[n] for n in dropped_names}
        added_tbl_map   = {n: new_tables[n] for n in added_names}
        table_renames   = detect_table_renames(dropped_tbl_map, added_tbl_map)

        for m in table_renames:
            rename_map[m.old_name] = m.new_name
            ops.append(DiffOp(
                kind=DiffKind.RENAME_TABLE,
                table=m.old_name,
                old_name=m.old_name,
                new_name=m.new_name,
                details={"similarity_score": round(m.score, 4)},
                reason=(
                    f"Table '{m.old_name}' was removed and '{m.new_name}' was added "
                    f"with {round(m.score * 100, 1)}% structural similarity "
                    f"— treating as a rename instead of DROP+CREATE."
                ),
            ))
            dropped_names.discard(m.old_name)
            added_names.discard(m.new_name)

    # ── Step 2: Remaining dropped tables ────────────
    for name in sorted(dropped_names):
        ops.append(DiffOp(
            kind=DiffKind.DROP_TABLE,
            table=name,
            reason=f"Table '{name}' exists in the old snapshot but not in the new one.",
        ))

    # ── Step 3: Remaining added tables ──────────────
    for name in sorted(added_names):
        tbl = new_tables[name]
        ops.append(DiffOp(
            kind=DiffKind.ADD_TABLE,
            table=name,
            details={
                "columns": [c.name for c in tbl.columns],
                "column_count": len(tbl.columns),
            },
            reason=f"Table '{name}' is present in the new snapshot but not in the old one.",
        ))

    # ── Step 4: Diff common + renamed tables ─────────
    pairs: List[Tuple[str, str]] = [(n, n) for n in sorted(common_names)]
    for old_name, new_name in rename_map.items():
        pairs.append((old_name, new_name))

    for old_name, new_name in sorted(pairs):
        old_tbl = old_tables[old_name]
        new_tbl = new_tables[new_name]
        ops.extend(_diff_table(old_tbl, new_tbl, detect_renames=detect_renames))

    return SchemaDiff(
        from_version=old.version,
        to_version=new.version,
        ops=ops,
    )


# ─────────────────────────────────────────────────────
# Table-level diff
# ─────────────────────────────────────────────────────

def _diff_table(
    old: TableIR,
    new: TableIR,
    detect_renames: bool = True,
) -> List[DiffOp]:
    ops: List[DiffOp] = []
    table_name = new.name   # use the "new" name as canonical

    old_col_map = old.column_map()
    new_col_map = new.column_map()

    dropped_cols = sorted(set(old_col_map) - set(new_col_map))
    added_cols   = sorted(set(new_col_map) - set(old_col_map))
    common_cols  = sorted(set(old_col_map) & set(new_col_map))

    # ── Column renames ───────────────────────────────
    col_rename_map: Dict[str, str] = {}  # old_col -> new_col

    if detect_renames and dropped_cols and added_cols:
        col_renames = detect_column_renames(old, new, dropped_cols, added_cols)
        for m in col_renames:
            col_rename_map[m.old_name] = m.new_name
            ops.append(DiffOp(
                kind=DiffKind.RENAME_COLUMN,
                table=table_name,
                column=m.new_name,
                old_name=m.old_name,
                new_name=m.new_name,
                details={"similarity_score": round(m.score, 4)},
                reason=(
                    f"Column '{old.name}.{m.old_name}' was removed and "
                    f"'{new.name}.{m.new_name}' was added with "
                    f"{round(m.score * 100, 1)}% similarity — treating as rename."
                ),
            ))
            dropped_cols.remove(m.old_name)
            added_cols.remove(m.new_name)

    # ── Remaining dropped columns ────────────────────
    for col_name in dropped_cols:
        col = old_col_map[col_name]
        ops.append(DiffOp(
            kind=DiffKind.DROP_COLUMN,
            table=table_name,
            column=col_name,
            details={"type": col.type, "nullable": col.nullable},
            reason=f"Column '{col_name}' was removed from table '{table_name}'.",
        ))

    # ── Remaining added columns ──────────────────────
    for col_name in added_cols:
        col = new_col_map[col_name]
        ops.append(DiffOp(
            kind=DiffKind.ADD_COLUMN,
            table=table_name,
            column=col_name,
            details={
                "type": col.type,
                "nullable": col.nullable,
                "default": col.default,
                "server_default": col.server_default,
            },
            reason=f"Column '{col_name}' ({col.type}) was added to table '{table_name}'.",
        ))

    # ── Modified columns ─────────────────────────────
    for col_name in common_cols:
        old_col = old_col_map[col_name]
        new_col = new_col_map[col_name]
        changes = _column_changes(old_col, new_col)
        if changes:
            ops.append(DiffOp(
                kind=DiffKind.MODIFY_COLUMN,
                table=table_name,
                column=col_name,
                details={"changes": changes},
                reason=_modification_reason(table_name, col_name, changes),
            ))

    # ── Index diff ───────────────────────────────────
    ops.extend(_diff_indexes(old, new))

    return ops


# ─────────────────────────────────────────────────────
# Column change details
# ─────────────────────────────────────────────────────

_WATCHED_ATTRS = ("type", "nullable", "unique", "server_default", "default", "primary_key")


def _column_changes(old: ColumnIR, new: ColumnIR) -> Dict[str, Dict]:
    """Return a dict of {attr: {"from": ..., "to": ...}} for differing attrs."""
    changes = {}
    for attr in _WATCHED_ATTRS:
        ov = getattr(old, attr)
        nv = getattr(new, attr)
        if ov != nv:
            changes[attr] = {"from": ov, "to": nv}
    return changes


def _modification_reason(table: str, col: str, changes: Dict) -> str:
    parts = []
    for attr, diff in changes.items():
        parts.append(f"{attr} changed from '{diff['from']}' to '{diff['to']}'")
    return f"Column '{table}.{col}' was modified: {'; '.join(parts)}."


# ─────────────────────────────────────────────────────
# Index diff
# ─────────────────────────────────────────────────────

def _diff_indexes(old: TableIR, new: TableIR) -> List[DiffOp]:
    ops: List[DiffOp] = []
    table_name = new.name

    old_idx_map = old.index_map()
    new_idx_map = new.index_map()

    for name in sorted(set(old_idx_map) - set(new_idx_map)):
        idx = old_idx_map[name]
        ops.append(DiffOp(
            kind=DiffKind.DROP_INDEX,
            table=table_name,
            details={"index_name": name, "columns": idx.columns, "unique": idx.unique},
            reason=f"Index '{name}' on table '{table_name}' was removed.",
        ))

    for name in sorted(set(new_idx_map) - set(old_idx_map)):
        idx = new_idx_map[name]
        ops.append(DiffOp(
            kind=DiffKind.ADD_INDEX,
            table=table_name,
            details={"index_name": name, "columns": idx.columns, "unique": idx.unique},
            reason=f"Index '{name}' on table '{table_name}' was added.",
        ))

    # Changed indexes (same name, different definition)
    for name in sorted(set(old_idx_map) & set(new_idx_map)):
        oi = old_idx_map[name]
        ni = new_idx_map[name]
        if oi.columns != ni.columns or oi.unique != ni.unique:
            ops.append(DiffOp(
                kind=DiffKind.DROP_INDEX,
                table=table_name,
                details={"index_name": name, "columns": oi.columns, "unique": oi.unique},
                reason=f"Index '{name}' definition changed — dropping old version.",
            ))
            ops.append(DiffOp(
                kind=DiffKind.ADD_INDEX,
                table=table_name,
                details={"index_name": name, "columns": ni.columns, "unique": ni.unique},
                reason=f"Index '{name}' definition changed — creating new version.",
            ))

    return ops

