"""
Safety Engine
=============

Annotates each DiffOp with:
  - risk       -- SAFE / CAUTION / DANGER
  - reason     -- human-readable "why this change is risky"
  - suggestion -- actionable mitigation advice

Risk matrix
-----------

| Operation            | Risk     | Reason                                    |
|----------------------|----------|-------------------------------------------|
| ADD_TABLE            | SAFE     | additive, no existing data affected       |
| RENAME_TABLE         | CAUTION  | application code may break                |
| DROP_TABLE           | DANGER   | permanent data loss                       |
| ADD_COLUMN nullable  | SAFE     | no existing rows change                   |
| ADD_COLUMN NOT NULL  | CAUTION  | existing rows need a valid default        |
| ADD_COLUMN NOT NULL  | DANGER   | ... and no default supplied               |
| RENAME_COLUMN        | CAUTION  | application queries / ORM mappings        |
| DROP_COLUMN          | DANGER   | permanent data loss                       |
| MODIFY_COLUMN type   | CAUTION  | implicit cast; may truncate / lose data   |
| MODIFY_COLUMN type   | DANGER   | incompatible type change (e.g. str->int)  |
| MODIFY_COLUMN null-> | DANGER   | rows with NULL would violate constraint   |
| ADD_INDEX unique     | CAUTION  | may fail if duplicates exist              |
| DROP_INDEX           | SAFE     | only performance impact                   |
| ADD_FK               | CAUTION  | may fail if orphan rows exist             |
| DROP_FK              | SAFE     | only referential integrity removed        |
"""

from __future__ import annotations

import re

from .models import DiffKind, DiffOp, RiskLevel, SchemaDiff


# ─────────────────────────────────────────────────────
# Type-compatibility helper
# ─────────────────────────────────────────────────────

_NUMERIC_TYPES = re.compile(
    r"^(INT|INTEGER|BIGINT|SMALLINT|TINYINT|MEDIUMINT|DECIMAL|NUMERIC|FLOAT|DOUBLE|REAL)",
    re.I,
)
_STRING_TYPES = re.compile(r"^(VARCHAR|CHAR|TEXT|TINYTEXT|MEDIUMTEXT|LONGTEXT)", re.I)
_DATE_TYPES   = re.compile(r"^(DATE|DATETIME|TIMESTAMP|TIME)", re.I)


def _type_family(t: str) -> str:
    t = t.upper()
    if _NUMERIC_TYPES.match(t):
        return "numeric"
    if _STRING_TYPES.match(t):
        return "string"
    if _DATE_TYPES.match(t):
        return "date"
    return "other"


def _type_change_risk(from_type: str, to_type: str) -> RiskLevel:
    """Assess risk of changing a column type."""
    ff = _type_family(from_type)
    tf = _type_family(to_type)
    if ff == tf:
        # Same family — might still truncate (e.g. VARCHAR(255) -> VARCHAR(50))
        return RiskLevel.CAUTION
    # Cross-family — high risk of data corruption
    return RiskLevel.DANGER


# ─────────────────────────────────────────────────────
# Per-operation evaluators
# ─────────────────────────────────────────────────────

def _assess(op: DiffOp) -> DiffOp:
    """Return a copy of op with risk / reason / suggestion populated."""
    try:
        op = op.model_copy()    # pydantic v2
    except AttributeError:
        op = op.copy()          # pydantic v1

    if op.kind == DiffKind.ADD_TABLE:
        op.risk = RiskLevel.SAFE
        op.reason = f"Adding new table '{op.table}' — no existing data is affected."

    elif op.kind == DiffKind.DROP_TABLE:
        op.risk = RiskLevel.DANGER
        op.reason = (
            f"Dropping table '{op.table}' — all rows gone, no undo without a backup."
        )
        op.suggestion = (
            "Back up the table first. Consider RENAME instead of DROP. "
            "Add --allow-danger to override."
        )

    elif op.kind == DiffKind.RENAME_TABLE:
        op.risk = RiskLevel.CAUTION
        op.reason = (
            f"Renaming table '{op.old_name}' -> '{op.new_name}'. "
            "Anything querying the old name directly will break."
        )
        op.suggestion = (
            "One option: keep a VIEW with the old name while you update the codebase, "
            "then drop it after cutover."
        )

    elif op.kind == DiffKind.ADD_COLUMN:
        nullable = op.details.get("nullable", True)
        has_default = op.details.get("server_default") or op.details.get("default")

        if nullable or has_default:
            op.risk = RiskLevel.SAFE
            op.reason = (
                f"Adding nullable column '{op.column}' to '{op.table}'. "
                "Existing rows will receive NULL — no data change."
            )
        else:
            op.risk = RiskLevel.DANGER
            op.reason = (
                f"Adding NOT NULL column '{op.column}' without a default to '{op.table}'. "
                "Existing rows cannot satisfy the constraint."
            )
            op.suggestion = (
                "Add a server_default so existing rows get a valid value. "
                "Alternatively, add as nullable first, backfill, then add NOT NULL."
            )

    elif op.kind == DiffKind.DROP_COLUMN:
        op.risk = RiskLevel.DANGER
        op.reason = (
            f"Dropping column '{op.column}' from '{op.table}' — all data in that column is gone."
        )
        op.suggestion = (
            "Consider marking it nullable/unused first, then dropping in a later migration."
        )

    elif op.kind == DiffKind.RENAME_COLUMN:
        op.risk = RiskLevel.CAUTION
        op.reason = (
            f"Renaming column '{op.old_name}' -> '{op.new_name}' in '{op.table}'. "
            "Any ORM mapping, SQL query, or stored procedure using the old name will break."
        )
        op.suggestion = (
            "Use a two-phase deploy: (1) add the new column, copy data, update app, "
            "(2) drop the old column after cutover."
        )

    elif op.kind == DiffKind.MODIFY_COLUMN:
        changes = op.details.get("changes", {})
        max_risk = RiskLevel.SAFE

        reasons = []
        suggestions = []

        if "type" in changes:
            risk = _type_change_risk(changes["type"]["from"], changes["type"]["to"])
            if risk.value > max_risk.value:
                max_risk = risk
            reasons.append(
                f"Type changed from '{changes['type']['from']}' to "
                f"'{changes['type']['to']}' — may truncate or corrupt data."
            )
            suggestions.append(
                "Check existing values are compatible with the new type before applying."
            )

        if "nullable" in changes:
            if changes["nullable"]["from"] is True and changes["nullable"]["to"] is False:
                # nullable -> NOT NULL: rows with NULL will break
                if max_risk != RiskLevel.DANGER:
                    max_risk = RiskLevel.DANGER
                reasons.append(
                    "Column becomes NOT NULL — existing NULL rows will violate the constraint."
                )
                suggestions.append(
                    "Backfill NULL values before applying this constraint. "
                    "Use: UPDATE {table} SET {col} = <default> WHERE {col} IS NULL".format(
                        table=op.table, col=op.column
                    )
                )

        op.risk = max_risk
        if reasons:
            op.reason = " ".join(reasons)
        if suggestions:
            op.suggestion = " ".join(suggestions)

        if op.risk == RiskLevel.SAFE:
            op.reason = (
                f"Column '{op.column}' in '{op.table}' changed: "
                + "; ".join(
                    f"{k} {v['from']!r}->{v['to']!r}" for k, v in changes.items()
                )
            )

    elif op.kind == DiffKind.ADD_INDEX:
        if op.details.get("unique"):
            op.risk = RiskLevel.CAUTION
            op.reason = (
                f"Adding UNIQUE index '{op.details.get('index_name')}' on '{op.table}'. "
                "Will fail if duplicate values already exist in the indexed columns."
            )
            op.suggestion = (
                "Check for duplicate values first: "
                "SELECT {cols}, COUNT(*) FROM {table} GROUP BY {cols} HAVING COUNT(*)>1".format(
                    table=op.table,
                    cols=", ".join(op.details.get("columns", [])),
                )
            )
        else:
            op.risk = RiskLevel.SAFE
            op.reason = (
                f"Adding non-unique index '{op.details.get('index_name')}' on '{op.table}'. "
                "No data is affected; only query performance changes."
            )

    elif op.kind == DiffKind.DROP_INDEX:
        op.risk = RiskLevel.SAFE
        op.reason = (
            f"Dropping index '{op.details.get('index_name')}' from '{op.table}'. "
            "No data loss — only query performance may be affected."
        )

    elif op.kind == DiffKind.ADD_FK:
        op.risk = RiskLevel.CAUTION
        op.reason = (
            f"Adding foreign key on '{op.table}'. Will fail if orphan rows exist."
        )
        op.suggestion = "Check for orphan rows before applying."

    elif op.kind == DiffKind.DROP_FK:
        op.risk = RiskLevel.SAFE
        op.reason = (
            f"Dropping foreign key from '{op.table}'. "
            "Referential integrity won't be enforced at DB level anymore."
        )

    return op


# ─────────────────────────────────────────────────────
# Public API
# ─────────────────────────────────────────────────────

def annotate(diff: SchemaDiff) -> SchemaDiff:
    """
    Return a new SchemaDiff with every DiffOp annotated with risk / reason /
    suggestion by the safety engine.
    """
    annotated_ops = [_assess(op) for op in diff.ops]
    try:
        return diff.model_copy(update={"ops": annotated_ops})   # pydantic v2
    except AttributeError:
        return diff.copy(update={"ops": annotated_ops})          # pydantic v1


def safety_report(diff: SchemaDiff) -> dict:
    """Return a summary dict of risk counts and dangerous ops."""
    counts = {r.value: 0 for r in RiskLevel}
    danger_ops = []
    caution_ops = []

    for op in diff.ops:
        counts[op.risk.value] += 1
        if op.risk == RiskLevel.DANGER:
            danger_ops.append(op)
        elif op.risk == RiskLevel.CAUTION:
            caution_ops.append(op)

    return {
        "total_ops": len(diff.ops),
        "risk_counts": counts,
        "danger_ops": danger_ops,
        "caution_ops": caution_ops,
        "is_safe": not danger_ops,
    }

