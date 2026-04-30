"""
Migration Graph Engine
======================

Builds a Directed Acyclic Graph (DAG) of migration steps using networkx.
Each node is a MigrationStep identified by a deterministic content hash.
Edges represent depends_on relationships derived from:

  1. FK ordering: a table's ADD_COLUMN that references another table must run
     after that table's ADD_TABLE step.
  2. Sequential within a table: for the same table, DDL ops are ordered:
     RENAME_TABLE -> ADD_COLUMN -> MODIFY_COLUMN -> ADD_INDEX -> DROP_INDEX
     -> DROP_COLUMN -> DROP_TABLE
  3. DANGER ops are isolated into their own steps so the operator can review
     each individually.

The graph supports:
  - topological_order() -- deterministic execution order
  - validate()          -- cycle detection
  - visualise_ascii()   -- ASCII adjacency list for terminals
  - to_dot()            -- Graphviz DOT format for external rendering
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from typing import Dict, List

import networkx as nx

from .models import (
    DiffKind,
    DiffOp,
    MigrationPlan,
    MigrationStep,
    RiskLevel,
    SchemaDiff,
)
from .sql_generator import generate_sql

# Within-table ordering priority (lower = earlier)
_KIND_PRIORITY: Dict[DiffKind, int] = {
    DiffKind.RENAME_TABLE:  0,
    DiffKind.ADD_TABLE:     1,
    DiffKind.RENAME_COLUMN: 2,
    DiffKind.ADD_COLUMN:    3,
    DiffKind.MODIFY_COLUMN: 4,
    DiffKind.ADD_INDEX:     5,
    DiffKind.ADD_FK:        6,
    DiffKind.DROP_FK:       7,
    DiffKind.DROP_INDEX:    8,
    DiffKind.DROP_COLUMN:   9,
    DiffKind.DROP_TABLE:    10,
}


# ─────────────────────────────────────────────────────
# Step ID generation
# ─────────────────────────────────────────────────────

def _step_id(op: DiffOp) -> str:
    """Deterministic 12-hex-char ID derived from the op's content."""
    raw = json.dumps(
        {
            "kind":   op.kind.value,
            "table":  op.table,
            "column": op.column,
            "old":    op.old_name,
            "new":    op.new_name,
        },
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode()).hexdigest()[:12]


# ─────────────────────────────────────────────────────
# Build the migration graph
# ─────────────────────────────────────────────────────

class MigrationGraph:
    """
    A networkx DiGraph where each node represents a MigrationStep.

    Attributes
    ----------
    G : nx.DiGraph
        The underlying directed graph.  Node attribute "step" holds the
        MigrationStep for that node.
    """

    def __init__(self):
        self.G: nx.DiGraph = nx.DiGraph()
        self._steps: Dict[str, MigrationStep] = {}

    # ── Construction ──────────────────────────────────

    def add_step(self, step: MigrationStep) -> None:
        self._steps[step.id] = step
        self.G.add_node(step.id, step=step, risk=step.risk.value)
        for dep_id in step.depends_on:
            if dep_id in self._steps:
                self.G.add_edge(dep_id, step.id)

    def add_dependency(self, from_id: str, to_id: str) -> None:
        """Add an explicit dependency edge: from_id must run before to_id."""
        if from_id in self._steps and to_id in self._steps:
            self.G.add_edge(from_id, to_id)

    # ── Analysis ──────────────────────────────────────

    def validate(self) -> List[str]:
        """Return a list of error strings.  Empty = graph is valid."""
        errors = []
        if not nx.is_directed_acyclic_graph(self.G):
            cycles = list(nx.find_cycle(self.G))
            errors.append(f"Circular dependency detected: {cycles}")
        unknown_deps = [
            (sid, dep)
            for sid, step in self._steps.items()
            for dep in step.depends_on
            if dep not in self._steps
        ]
        for sid, dep in unknown_deps:
            errors.append(f"Step '{sid}' depends on unknown step '{dep}'")
        return errors

    def topological_order(self) -> List[MigrationStep]:
        """Return steps sorted in safe execution order."""
        try:
            node_ids = list(nx.topological_sort(self.G))
        except nx.NetworkXUnfeasible:
            raise RuntimeError(
                "Migration graph has a cycle — cannot determine execution order. "
                "Run validate() for details."
            )
        return [self._steps[nid] for nid in node_ids if nid in self._steps]

    def steps_by_risk(self, risk: RiskLevel) -> List[MigrationStep]:
        return [s for s in self._steps.values() if s.risk == risk]

    # ── Visualisation ─────────────────────────────────

    def visualise_ascii(self) -> str:
        lines = ["Migration DAG:", "=" * 40]
        for node_id in nx.topological_sort(self.G):
            step = self._steps.get(node_id)
            if not step:
                continue
            risk_tag = f"[{step.risk.value.upper()}]"
            preds = list(self.G.predecessors(node_id))
            dep_str = f" <- deps: {preds}" if preds else ""
            lines.append(f"  {node_id}  {risk_tag}  {step.description[:60]}{dep_str}")
        return "\n".join(lines)

    def to_dot(self) -> str:
        """Return a Graphviz DOT string for external rendering."""
        lines = ["digraph MigrationGraph {", '  rankdir="LR";']
        colour_map = {
            RiskLevel.SAFE:    "#2ecc71",
            RiskLevel.CAUTION: "#f39c12",
            RiskLevel.DANGER:  "#e74c3c",
        }
        for node_id, data in self.G.nodes(data=True):
            step = self._steps.get(node_id)
            if not step:
                continue
            colour = colour_map.get(step.risk, "#aaaaaa")
            label  = step.description[:40].replace('"', "'")
            lines.append(
                f'  "{node_id}" [label="{label}", style=filled, fillcolor="{colour}"];'
            )
        for u, v in self.G.edges():
            lines.append(f'  "{u}" -> "{v}";')
        lines.append("}")
        return "\n".join(lines)

    def to_plan(self, from_version: str, to_version: str) -> MigrationPlan:
        ordered = self.topological_order()
        return MigrationPlan(
            from_version=from_version,
            to_version=to_version,
            steps=ordered,
        )


# ─────────────────────────────────────────────────────
# Graph builder from SchemaDiff
# ─────────────────────────────────────────────────────

def build_graph(diff: SchemaDiff, dialect: str = "mysql") -> MigrationGraph:
    """
    Convert a (safety-annotated) SchemaDiff into a MigrationGraph.

    Strategy
    --------
    - One MigrationStep per DiffOp.
    - Within the same table, steps are ordered by _KIND_PRIORITY.
    - ADD_TABLE steps for referenced tables are added as deps of
      steps that add FK columns pointing to them.
    - DANGER steps are flagged so the CLI can warn the operator.
    """
    graph = MigrationGraph()
    sql_results = generate_sql(diff, dialect=dialect)

    # Map table -> list of step IDs in priority order
    table_step_ids: Dict[str, List[str]] = defaultdict(list)
    # Map table_name -> first ADD_TABLE step ID (for FK deps)
    add_table_ids: Dict[str, str] = {}

    steps_in_order: List[MigrationStep] = []

    for op, up_sql, down_sql in sorted(
        sql_results,
        key=lambda x: (_KIND_PRIORITY.get(x[0].kind, 99), x[0].table, x[0].column or ""),
    ):
        step_id = _step_id(op)
        if step_id in graph._steps:
            continue  # de-dup

        step = MigrationStep(
            id=step_id,
            description=op.reason or f"{op.kind.value} on {op.table}",
            sql_up=up_sql,
            sql_down=down_sql,
            ops=[op],
            risk=op.risk,
        )
        steps_in_order.append(step)

        if op.kind == DiffKind.ADD_TABLE:
            add_table_ids[op.table] = step_id

    # Second pass: wire within-table ordering and FK dependencies
    for step in steps_in_order:
        op = step.ops[0]
        tbl = op.table
        prev_steps = table_step_ids[tbl]

        if prev_steps:
            step.depends_on = [prev_steps[-1]]

        # FK dep: if this column references another table, depend on its ADD_TABLE
        fk_target = op.details.get("foreign_key_table")
        if fk_target and fk_target in add_table_ids:
            dep_id = add_table_ids[fk_target]
            if dep_id not in step.depends_on:
                step.depends_on.append(dep_id)

        graph.add_step(step)
        table_step_ids[tbl].append(step.id)

    return graph

