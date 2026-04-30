"""
Pydantic-based Intermediate Representation (IR) for database schema objects.

These models serve as the canonical, serialisable representation of a schema
at a given point in time (a "snapshot").  They are dialect-agnostic so the
same IR can later drive MySQL, PostgreSQL, or SQLite SQL generators.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


# ─────────────────────────────────────────────
# Enum helpers
# ─────────────────────────────────────────────

class DiffKind(str, Enum):
    """Top-level category of a single schema change."""
    ADD_TABLE       = "add_table"
    DROP_TABLE      = "drop_table"
    RENAME_TABLE    = "rename_table"
    ADD_COLUMN      = "add_column"
    DROP_COLUMN     = "drop_column"
    RENAME_COLUMN   = "rename_column"
    MODIFY_COLUMN   = "modify_column"
    ADD_INDEX       = "add_index"
    DROP_INDEX      = "drop_index"
    ADD_FK          = "add_fk"
    DROP_FK         = "drop_fk"


class RiskLevel(str, Enum):
    """Safety classification for a migration operation."""
    SAFE     = "safe"       # no data movement; fully reversible
    CAUTION  = "caution"    # may affect rows; needs review
    DANGER   = "danger"     # irreversible or causes data loss


# ─────────────────────────────────────────────
# Schema IR
# ─────────────────────────────────────────────

class ForeignKeyIR(BaseModel):
    name: Optional[str] = None
    referred_table: str
    referred_columns: List[str]
    local_columns: List[str]
    on_delete: Optional[str] = None
    on_update: Optional[str] = None


class IndexIR(BaseModel):
    name: str
    columns: List[str]
    unique: bool = False


class ColumnIR(BaseModel):
    name: str
    type: str                          # normalised type string, e.g. "VARCHAR(50)"
    nullable: bool = True
    primary_key: bool = False
    unique: bool = False
    default: Optional[Any] = None
    server_default: Optional[str] = None
    autoincrement: bool = False
    comment: Optional[str] = None

    # derived — set by snapshot engine
    foreign_key: Optional[str] = None  # "table.column"


class TableIR(BaseModel):
    name: str
    columns: List[ColumnIR] = Field(default_factory=list)
    indexes: List[IndexIR] = Field(default_factory=list)
    foreign_keys: List[ForeignKeyIR] = Field(default_factory=list)
    db_schema: Optional[str] = Field(None, alias="schema")
    comment: Optional[str] = None

    model_config = {"populate_by_name": True}

    def column_map(self) -> Dict[str, ColumnIR]:
        return {c.name: c for c in self.columns}

    def index_map(self) -> Dict[str, IndexIR]:
        return {i.name: i for i in self.indexes}


class SchemaSnapshot(BaseModel):
    """Full serialisable representation of a DB schema at one point in time."""
    version: str                        # semver or commit SHA
    captured_at: str = Field(
        default_factory=lambda: datetime.utcnow().isoformat()
    )
    dialect: str = "mysql"
    source: str = "model"               # "model" | "live_db"
    tables: Dict[str, TableIR] = Field(default_factory=dict)

    def table(self, name: str) -> Optional[TableIR]:
        return self.tables.get(name)


# ─────────────────────────────────────────────
# Diff IR
# ─────────────────────────────────────────────

class DiffOp(BaseModel):
    """A single schema change detected by the differ."""
    kind: DiffKind
    table: str
    column: Optional[str] = None        # for column-level ops
    old_name: Optional[str] = None      # for renames
    new_name: Optional[str] = None      # for renames
    details: Dict[str, Any] = Field(default_factory=dict)

    # Populated by safety engine
    risk: RiskLevel = RiskLevel.SAFE
    reason: str = ""                    # human-readable explanation
    suggestion: Optional[str] = None    # how to mitigate risk


class SchemaDiff(BaseModel):
    """Result of comparing two SchemaSnapshots."""
    from_version: str
    to_version: str
    ops: List[DiffOp] = Field(default_factory=list)

    @property
    def has_danger(self) -> bool:
        return any(op.risk == RiskLevel.DANGER for op in self.ops)

    @property
    def has_caution(self) -> bool:
        return any(op.risk == RiskLevel.CAUTION for op in self.ops)

    def by_table(self) -> Dict[str, List[DiffOp]]:
        result: Dict[str, List[DiffOp]] = {}
        for op in self.ops:
            result.setdefault(op.table, []).append(op)
        return result


# ─────────────────────────────────────────────
# Migration IR
# ─────────────────────────────────────────────

class MigrationStep(BaseModel):
    """One executable unit in a migration plan."""
    id: str                             # deterministic hash
    description: str                    # "Why this step exists"
    sql_up: List[str] = Field(default_factory=list)
    sql_down: List[str] = Field(default_factory=list)
    ops: List[DiffOp] = Field(default_factory=list)
    depends_on: List[str] = Field(default_factory=list)   # step IDs
    risk: RiskLevel = RiskLevel.SAFE


class MigrationPlan(BaseModel):
    """Ordered (topological) list of MigrationSteps derived from a SchemaDiff."""
    from_version: str
    to_version: str
    steps: List[MigrationStep] = Field(default_factory=list)
    generated_at: str = Field(
        default_factory=lambda: datetime.utcnow().isoformat()
    )

    @property
    def is_safe(self) -> bool:
        return all(s.risk != RiskLevel.DANGER for s in self.steps)

