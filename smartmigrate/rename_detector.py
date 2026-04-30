"""
Rename Intelligence Engine
==========================

Alembic's autogenerate treats every rename as DROP + CREATE.
This module detects renames by measuring structural similarity between
"orphaned" (removed) and "added" schema objects.

Similarity is computed using a composite score:

Column similarity
-----------------
  score = w_name * name_sim + w_type * type_sim + w_pos * pos_sim

  - name_sim  -- SequenceMatcher ratio on column names            (0..1)
  - type_sim  -- 1.0 if base types match, 0.5 if compatible      (0..1)
  - pos_sim   -- 1.0 if ordinal position is identical             (0..1)

Table similarity
----------------
  score = col_jaccard(old_cols, new_cols)   (0..1)
  Tables are considered a rename when score > TABLE_RENAME_THRESHOLD.

Thresholds are configurable via environment variables:
  SMARTMIG_COL_RENAME_THRESHOLD   (default 0.72)
  SMARTMIG_TABLE_RENAME_THRESHOLD (default 0.60)
"""

from __future__ import annotations

import os
import re
from difflib import SequenceMatcher
from typing import Dict, List, Tuple

from .models import ColumnIR, TableIR

# ─────────────────────────────────────────────────────
# Thresholds
# ─────────────────────────────────────────────────────
COL_RENAME_THRESHOLD   = float(os.getenv("SMARTMIG_COL_RENAME_THRESHOLD",   "0.72"))
TABLE_RENAME_THRESHOLD = float(os.getenv("SMARTMIG_TABLE_RENAME_THRESHOLD", "0.60"))

# Weights for column score
W_NAME = 0.55
W_TYPE = 0.30
W_POS  = 0.15


# ─────────────────────────────────────────────────────
# Type helpers
# ─────────────────────────────────────────────────────

_BASE_TYPE_RE = re.compile(r"^([A-Z]+)")

# Groups of compatible types — any two types in the same group get 0.5 score
_COMPAT_GROUPS: List[frozenset] = [
    frozenset({"INT", "INTEGER", "BIGINT", "SMALLINT", "TINYINT", "MEDIUMINT"}),
    frozenset({"VARCHAR", "CHAR", "TEXT", "TINYTEXT", "MEDIUMTEXT", "LONGTEXT", "STRING"}),
    frozenset({"DECIMAL", "NUMERIC", "FLOAT", "DOUBLE", "REAL"}),
    frozenset({"DATE", "DATETIME", "TIMESTAMP", "TIME"}),
    frozenset({"BLOB", "BINARY", "VARBINARY", "LONGBLOB", "MEDIUMBLOB", "TINYBLOB"}),
]


def _base_type(type_str: str) -> str:
    m = _BASE_TYPE_RE.match(type_str.upper())
    return m.group(1) if m else type_str.upper()


def _type_similarity(a: str, b: str) -> float:
    ba, bb = _base_type(a), _base_type(b)
    if ba == bb:
        return 1.0
    for group in _COMPAT_GROUPS:
        if ba in group and bb in group:
            return 0.5
    return 0.0


# ─────────────────────────────────────────────────────
# Column similarity
# ─────────────────────────────────────────────────────

def _name_sim(a: str, b: str) -> float:
    return SequenceMatcher(None, a.lower(), b.lower()).ratio()


def column_similarity(
    col_a: ColumnIR,
    col_b: ColumnIR,
    pos_a: int,
    pos_b: int,
) -> float:
    """Return a 0..1 similarity score between two columns."""
    name_s = _name_sim(col_a.name, col_b.name)
    type_s = _type_similarity(col_a.type, col_b.type)
    pos_s  = 1.0 if pos_a == pos_b else max(0.0, 1.0 - abs(pos_a - pos_b) / 10.0)
    return W_NAME * name_s + W_TYPE * type_s + W_POS * pos_s


# ─────────────────────────────────────────────────────
# Column rename detection
# ─────────────────────────────────────────────────────

class ColumnRenameMatch:
    __slots__ = ("old_name", "new_name", "score")

    def __init__(self, old_name: str, new_name: str, score: float):
        self.old_name = old_name
        self.new_name = new_name
        self.score = score

    def __repr__(self) -> str:
        return f"ColumnRenameMatch({self.old_name!r} -> {self.new_name!r}, score={self.score:.3f})"


def detect_column_renames(
    table_old: TableIR,
    table_new: TableIR,
    dropped_cols: List[str],
    added_cols: List[str],
) -> List[ColumnRenameMatch]:
    """
    Given the sets of dropped and added column names in a table, return
    the best rename pairings above COL_RENAME_THRESHOLD.

    Each column is used at most once (greedy best-first assignment).
    """
    old_map = table_old.column_map()
    new_map = table_new.column_map()
    old_order = [c.name for c in table_old.columns]
    new_order = [c.name for c in table_new.columns]

    candidates: List[Tuple[float, str, str]] = []
    for d in dropped_cols:
        for a in added_cols:
            score = column_similarity(
                old_map[d],
                new_map[a],
                old_order.index(d),
                new_order.index(a),
            )
            if score >= COL_RENAME_THRESHOLD:
                candidates.append((score, d, a))

    # Best-first greedy assignment
    candidates.sort(key=lambda x: x[0], reverse=True)
    used_old: set = set()
    used_new: set = set()
    matches: List[ColumnRenameMatch] = []

    for score, old, new in candidates:
        if old in used_old or new in used_new:
            continue
        matches.append(ColumnRenameMatch(old_name=old, new_name=new, score=score))
        used_old.add(old)
        used_new.add(new)

    return matches


# ─────────────────────────────────────────────────────
# Table rename detection
# ─────────────────────────────────────────────────────

class TableRenameMatch:
    __slots__ = ("old_name", "new_name", "score")

    def __init__(self, old_name: str, new_name: str, score: float):
        self.old_name = old_name
        self.new_name = new_name
        self.score = score

    def __repr__(self) -> str:
        return f"TableRenameMatch({self.old_name!r} -> {self.new_name!r}, score={self.score:.3f})"


def _col_jaccard(table_a: TableIR, table_b: TableIR) -> float:
    """Column-name Jaccard similarity between two tables."""
    set_a = {c.name for c in table_a.columns}
    set_b = {c.name for c in table_b.columns}
    if not set_a and not set_b:
        return 1.0
    union = set_a | set_b
    inter = set_a & set_b
    return len(inter) / len(union)


def detect_table_renames(
    dropped_tables: Dict[str, TableIR],
    added_tables: Dict[str, TableIR],
) -> List[TableRenameMatch]:
    """
    Given dictionaries of completely dropped and completely added tables,
    return the best rename pairings above TABLE_RENAME_THRESHOLD.
    """
    candidates: List[Tuple[float, str, str]] = []
    for old_name, old_tbl in dropped_tables.items():
        for new_name, new_tbl in added_tables.items():
            name_s = _name_sim(old_name, new_name)
            col_s  = _col_jaccard(old_tbl, new_tbl)
            score  = 0.4 * name_s + 0.6 * col_s
            if score >= TABLE_RENAME_THRESHOLD:
                candidates.append((score, old_name, new_name))

    candidates.sort(key=lambda x: x[0], reverse=True)
    used_old: set = set()
    used_new: set = set()
    matches: List[TableRenameMatch] = []

    for score, old, new in candidates:
        if old in used_old or new in used_new:
            continue
        matches.append(TableRenameMatch(old_name=old, new_name=new, score=score))
        used_old.add(old)
        used_new.add(new)

    return matches

