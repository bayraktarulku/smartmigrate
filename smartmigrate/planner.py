"""
Dry-Run Planner
===============

Orchestrates the full pipeline:

  snapshot_old  --+
                   +--> differ --> safety --> graph --> plan
  snapshot_new  --+

and returns a MigrationPlan that can be:
  - Printed to terminal (dry-run)
  - Written to a .sql file
  - Written to a .json migration file (for version control)

Also handles incremental snapshots — saving and loading from disk so you
can track schema evolution over time.
"""

from __future__ import annotations

from pathlib import Path

from . import safety
from . import differ
from .graph import build_graph
from .models import MigrationPlan, SchemaDiff, SchemaSnapshot
from .snapshot import load_snapshot


# ─────────────────────────────────────────────────────
# High-level API
# ─────────────────────────────────────────────────────

def plan_from_snapshots(
    old: SchemaSnapshot,
    new: SchemaSnapshot,
    dialect: str = "mysql",
    detect_renames: bool = True,
) -> MigrationPlan:
    """
    Run the full pipeline on two snapshots and return a MigrationPlan.

    Parameters
    ----------
    old:
        Baseline SchemaSnapshot (previous state).
    new:
        Target SchemaSnapshot (desired state).
    dialect:
        SQL dialect for DDL generation.
    detect_renames:
        Enable rename detection (default True).
    """
    raw_diff     = differ.diff_snapshots(old, new, detect_renames=detect_renames)
    annotated    = safety.annotate(raw_diff)
    graph        = build_graph(annotated, dialect=dialect)
    graph.validate()  # raises RuntimeError on cycle
    return graph.to_plan(old.version, new.version)


def plan_from_files(
    old_path: str,
    new_path: str,
    dialect: str = "mysql",
    detect_renames: bool = True,
) -> MigrationPlan:
    """Load two snapshot JSON files and return a MigrationPlan."""
    old = load_snapshot(old_path)
    new = load_snapshot(new_path)
    return plan_from_snapshots(old, new, dialect=dialect, detect_renames=detect_renames)


# ─────────────────────────────────────────────────────
# Output helpers
# ─────────────────────────────────────────────────────

def render_sql_file(plan: MigrationPlan, direction: str = "up") -> str:
    """
    Render all SQL statements from the plan into a single SQL script.

    Parameters
    ----------
    plan:
        The migration plan to render.
    direction:
        ``"up"`` (forward migration) or ``"down"`` (rollback).
    """
    lines = [
        f"-- SmartMigrate: {plan.from_version} -> {plan.to_version}",
        f"-- Generated at: {plan.generated_at}",
        f"-- Direction: {direction.upper()}",
        f"-- Total steps: {len(plan.steps)}",
        "",
    ]

    steps = plan.steps if direction == "up" else list(reversed(plan.steps))
    sql_attr = "sql_up" if direction == "up" else "sql_down"

    for step in steps:
        lines.append(f"-- Step: {step.id}")
        lines.append(f"--   {step.description}")
        lines.append(f"--   Risk: {step.risk.value.upper()}")
        lines.append("-- " + "-" * 50)
        stmts = getattr(step, sql_attr)
        for stmt in stmts:
            lines.append(stmt)
        lines.append("")

    return "\n".join(lines)


def save_plan(plan: MigrationPlan, path: str) -> None:
    """Persist a MigrationPlan to a JSON file."""
    try:
        data = plan.model_dump_json(indent=2)       # pydantic v2
    except AttributeError:
        data = plan.json(indent=2)                  # pydantic v1
    Path(path).write_text(data)


def load_plan(path: str) -> MigrationPlan:
    """Load a MigrationPlan from a JSON file."""
    text = Path(path).read_text()
    try:
        return MigrationPlan.model_validate_json(text)    # pydantic v2
    except AttributeError:
        return MigrationPlan.parse_raw(text)              # pydantic v1


# ─────────────────────────────────────────────────────
# Diff-only helper (no graph needed)
# ─────────────────────────────────────────────────────

def quick_diff(
    old: SchemaSnapshot,
    new: SchemaSnapshot,
    detect_renames: bool = True,
) -> SchemaDiff:
    """Return a safety-annotated SchemaDiff without building the full graph."""
    raw  = differ.diff_snapshots(old, new, detect_renames=detect_renames)
    return safety.annotate(raw)

