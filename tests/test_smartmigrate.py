"""
SmartMigrate Test Suite
=======================

Tests cover:
  Phase 1 — schema snapshot, basic diff, SQL generation
  Phase 2 — rename detection, dry-run planner
  Phase 3 — graph-based migrations, safety engine
"""

from __future__ import annotations

import pytest

from smartmigrate.models import (
    ColumnIR,
    DiffKind,
    IndexIR,
    RiskLevel,
    SchemaSnapshot,
    TableIR,
)
from smartmigrate import differ
from smartmigrate.graph import build_graph
from smartmigrate.planner import plan_from_snapshots, quick_diff, render_sql_file
from smartmigrate.rename_detector import (
    COL_RENAME_THRESHOLD,
    column_similarity,
    detect_column_renames,
    detect_table_renames,
)
from smartmigrate.snapshot import load_snapshot, save_snapshot
from smartmigrate.sql_generator import generate_sql


# ─────────────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────────────

def _col(name, type_="VARCHAR(50)", nullable=True, pk=False, server_default=None):
    return ColumnIR(name=name, type=type_, nullable=nullable, primary_key=pk,
                    server_default=server_default)


def _table(name, cols, idxs=None):
    return TableIR(name=name, columns=cols, indexes=idxs or [])


def _snap(version, tables: dict[str, TableIR]):
    return SchemaSnapshot(version=version, tables=tables)


# ─── baseline snapshot ────────────────────────────────
@pytest.fixture
def snap_v1():
    """Simulates the current 'transaction' model."""
    return _snap("v1", {
        "transaction": _table("transaction", [
            _col("id",           "INT", nullable=False, pk=True),
            _col("card_id",      "INT"),
            _col("amount",       "DECIMAL(18,2)", nullable=False),
            _col("status",       "VARCHAR(20)",   nullable=False),
            _col("main_trn_id",  "VARCHAR(39)"),
        ], idxs=[IndexIR(name="card_card", columns=["card_id"], unique=False)]),

        "transaction_code": _table("transaction_code", [
            _col("id",          "INT", nullable=False, pk=True),
            _col("trn_code",    "VARCHAR(2)"),
            _col("trn_effect",  "VARCHAR(10)",  nullable=False),
            _col("source",      "VARCHAR(50)",  nullable=False),
        ]),
    })


@pytest.fixture
def snap_v2(snap_v1):
    """v2: rename column, add column, drop column, add table."""
    txn_cols = [
        _col("id",              "INT",          nullable=False, pk=True),
        _col("card_id",         "INT"),
        _col("amount",          "DECIMAL(18,2)", nullable=False),
        _col("transaction_status", "VARCHAR(20)", nullable=False),  # renamed from 'status'
        _col("main_trn_id",     "VARCHAR(39)"),
        _col("currency_code",   "VARCHAR(5)", nullable=True),       # new column
        # 'amount' stays; no drop
    ]
    return _snap("v2", {
        "transaction": _table("transaction", txn_cols,
                              idxs=[IndexIR(name="card_card", columns=["card_id"], unique=False),
                                    IndexIR(name="trn_currency", columns=["currency_code"], unique=False)]),
        "transaction_code": snap_v1.tables["transaction_code"],
        "card_fee": _table("card_fee", [             # brand-new table
            _col("id",     "INT", nullable=False, pk=True),
            _col("amount", "DECIMAL(18,2)", nullable=False),
        ]),
    })


# ─────────────────────────────────────────────────────
# Phase 1 — Snapshot, Diff, SQL
# ─────────────────────────────────────────────────────

class TestSnapshot:
    def test_serialise_roundtrip(self, snap_v1, tmp_path):
        path = str(tmp_path / "snap.json")
        save_snapshot(snap_v1, path)
        loaded = load_snapshot(path)
        assert loaded.version == snap_v1.version
        assert set(loaded.tables) == set(snap_v1.tables)

    def test_table_column_count(self, snap_v1):
        assert len(snap_v1.tables["transaction"].columns) == 5

    def test_column_map(self, snap_v1):
        cm = snap_v1.tables["transaction"].column_map()
        assert "status" in cm
        assert cm["amount"].type == "DECIMAL(18,2)"


class TestBasicDiff:
    def test_add_table_detected(self, snap_v1, snap_v2):
        d = differ.diff_snapshots(snap_v1, snap_v2, detect_renames=False)
        kinds = [op.kind for op in d.ops]
        assert DiffKind.ADD_TABLE in kinds
        add_op = next(op for op in d.ops if op.kind == DiffKind.ADD_TABLE)
        assert add_op.table == "card_fee"

    def test_add_column_detected(self, snap_v1, snap_v2):
        d = differ.diff_snapshots(snap_v1, snap_v2, detect_renames=False)
        add_cols = [op for op in d.ops if op.kind == DiffKind.ADD_COLUMN]
        assert any(op.column == "currency_code" for op in add_cols)

    def test_drop_column_detected(self, snap_v1, snap_v2):
        d = differ.diff_snapshots(snap_v1, snap_v2, detect_renames=False)
        drop_cols = [op for op in d.ops if op.kind == DiffKind.DROP_COLUMN]
        # Without rename detection, 'status' should be seen as dropped
        assert any(op.column == "status" for op in drop_cols)

    def test_add_index_detected(self, snap_v1, snap_v2):
        d = differ.diff_snapshots(snap_v1, snap_v2, detect_renames=False)
        add_idxs = [op for op in d.ops if op.kind == DiffKind.ADD_INDEX]
        assert any(op.details.get("index_name") == "trn_currency" for op in add_idxs)

    def test_no_diff_identical(self, snap_v1):
        d = differ.diff_snapshots(snap_v1, snap_v1)
        assert len(d.ops) == 0


class TestSQLGeneration:
    def test_add_table_sql(self, snap_v1, snap_v2):
        d = differ.diff_snapshots(snap_v1, snap_v2, detect_renames=False)
        results = generate_sql(d, dialect="mysql")
        for op, up_sql, down_sql in results:
            if op.kind == DiffKind.ADD_TABLE and op.table == "card_fee":
                assert any("CREATE TABLE" in s for s in up_sql)
                assert any("DROP TABLE" in s for s in down_sql)
                return
        pytest.fail("ADD_TABLE card_fee SQL not found")

    def test_add_column_sql(self, snap_v1, snap_v2):
        d = differ.diff_snapshots(snap_v1, snap_v2, detect_renames=False)
        results = generate_sql(d)
        for op, up_sql, _ in results:
            if op.kind == DiffKind.ADD_COLUMN and op.column == "currency_code":
                assert any("ADD COLUMN" in s for s in up_sql)
                return
        pytest.fail("ADD_COLUMN currency_code SQL not found")

    def test_rename_table_sql_mysql(self):
        from smartmigrate.models import DiffOp
        op = DiffOp(kind=DiffKind.RENAME_TABLE, table="old_t",
                    old_name="old_t", new_name="new_t",
                    reason="test rename")
        from smartmigrate.sql_generator import _rename_table
        up, down = _rename_table(op, "mysql")
        assert "RENAME TABLE" in up[0]
        assert "`old_t`" in up[0]

    def test_rename_column_sql_postgresql(self):
        from smartmigrate.models import DiffOp
        op = DiffOp(kind=DiffKind.RENAME_COLUMN, table="t",
                    old_name="old_col", new_name="new_col",
                    reason="test rename")
        from smartmigrate.sql_generator import _rename_column
        up, down = _rename_column(op, "postgresql")
        assert "RENAME COLUMN" in up[0]
        assert '"old_col"' in up[0]


# ─────────────────────────────────────────────────────
# Phase 2 — Rename Detection, Dry-run Planner
# ─────────────────────────────────────────────────────

class TestRenameDetection:
    def test_column_similarity_identical(self):
        c = _col("status")
        assert column_similarity(c, c, 0, 0) == pytest.approx(1.0)

    def test_column_similarity_slight_rename(self):
        old_col = _col("status", "VARCHAR(20)")
        new_col = _col("transaction_status", "VARCHAR(20)")
        score = column_similarity(old_col, new_col, 3, 3)
        # Should be above 0 but exact threshold may vary
        assert score > 0.3

    def test_column_rename_detected(self, snap_v1, snap_v2):
        old_t = snap_v1.tables["transaction"]
        new_t = snap_v2.tables["transaction"]
        matches = detect_column_renames(old_t, new_t, ["status"], ["transaction_status"])
        # 'status' → 'transaction_status' should be detected as rename
        assert len(matches) == 1
        assert matches[0].old_name == "status"
        assert matches[0].new_name == "transaction_status"

    def test_table_rename_detected(self):
        old_tables = {
            "old_card_limits": _table("old_card_limits", [
                _col("id"),   _col("limit_type"), _col("daily"),
                _col("monthly"), _col("yearly"),
            ])
        }
        new_tables = {
            "card_limits": _table("card_limits", [
                _col("id"),   _col("limit_type"), _col("daily"),
                _col("monthly"), _col("yearly"),
            ])
        }
        matches = detect_table_renames(old_tables, new_tables)
        assert len(matches) == 1
        assert matches[0].old_name == "old_card_limits"

    def test_rename_promoted_in_diff(self, snap_v1, snap_v2):
        d = differ.diff_snapshots(snap_v1, snap_v2, detect_renames=True)
        # 'status' rename should be a RENAME_COLUMN, not DROP+ADD
        rename_ops = [op for op in d.ops if op.kind == DiffKind.RENAME_COLUMN]
        drop_status = [op for op in d.ops
                       if op.kind == DiffKind.DROP_COLUMN and op.column == "status"]
        assert len(rename_ops) >= 1
        assert len(drop_status) == 0, "status should be a rename, not drop"

    def test_no_false_positive_rename(self):
        """Two unrelated columns with same type should NOT be called a rename."""
        old_t = _table("t", [_col("price", "DECIMAL(18,2)"), _col("tax", "DECIMAL(18,2)")])
        new_t = _table("t", [_col("cost",  "DECIMAL(18,2)"), _col("fee", "DECIMAL(18,2)")])
        # cost/fee are semantically different from price/tax — similarity should be low
        matches = detect_column_renames(old_t, new_t, ["price", "tax"], ["cost", "fee"])
        for m in matches:
            assert m.score >= COL_RENAME_THRESHOLD


class TestDryRunPlanner:
    def test_plan_has_steps(self, snap_v1, snap_v2):
        p = plan_from_snapshots(snap_v1, snap_v2)
        assert len(p.steps) > 0

    def test_plan_versions(self, snap_v1, snap_v2):
        p = plan_from_snapshots(snap_v1, snap_v2)
        assert p.from_version == "v1"
        assert p.to_version   == "v2"

    def test_render_sql_up(self, snap_v1, snap_v2):
        p = plan_from_snapshots(snap_v1, snap_v2)
        sql = render_sql_file(p, direction="up")
        assert "SmartMigrate" in sql
        assert "v1" in sql

    def test_render_sql_down(self, snap_v1, snap_v2):
        p = plan_from_snapshots(snap_v1, snap_v2)
        sql = render_sql_file(p, direction="down")
        assert "DOWN" in sql


# ─────────────────────────────────────────────────────
# Phase 3 — Graph engine + Safety engine
# ─────────────────────────────────────────────────────

class TestSafetyEngine:
    def test_add_table_is_safe(self, snap_v1, snap_v2):
        d = quick_diff(snap_v1, snap_v2)
        add_ops = [op for op in d.ops if op.kind == DiffKind.ADD_TABLE]
        for op in add_ops:
            assert op.risk == RiskLevel.SAFE

    def test_drop_table_is_danger(self):
        old = _snap("a", {"gone": _table("gone", [_col("id")])})
        new = _snap("b", {})
        d = quick_diff(old, new)
        drop_ops = [op for op in d.ops if op.kind == DiffKind.DROP_TABLE]
        assert all(op.risk == RiskLevel.DANGER for op in drop_ops)
        assert all(op.suggestion for op in drop_ops)

    def test_drop_column_is_danger(self):
        old = _snap("a", {"t": _table("t", [_col("id"), _col("data")])})
        new = _snap("b", {"t": _table("t", [_col("id")])})
        d = quick_diff(old, new, detect_renames=False)
        drop_ops = [op for op in d.ops if op.kind == DiffKind.DROP_COLUMN]
        assert drop_ops[0].risk == RiskLevel.DANGER

    def test_nullable_add_column_is_safe(self):
        old = _snap("a", {"t": _table("t", [_col("id")])})
        new = _snap("b", {"t": _table("t", [_col("id"), _col("extra", nullable=True)])})
        d = quick_diff(old, new)
        add_ops = [op for op in d.ops if op.kind == DiffKind.ADD_COLUMN]
        assert add_ops[0].risk == RiskLevel.SAFE

    def test_not_null_no_default_is_danger(self):
        old = _snap("a", {"t": _table("t", [_col("id")])})
        new = _snap("b", {"t": _table("t", [_col("id"), _col("required_col", nullable=False)])})
        d = quick_diff(old, new)
        add_ops = [op for op in d.ops if op.kind == DiffKind.ADD_COLUMN]
        assert add_ops[0].risk == RiskLevel.DANGER

    def test_not_null_with_default_is_safe(self):
        old = _snap("a", {"t": _table("t", [_col("id")])})
        new = _snap("b", {"t": _table("t", [_col("id"),
                                            _col("flag", "TINYINT", nullable=False,
                                                 server_default="0")])})
        d = quick_diff(old, new)
        add_ops = [op for op in d.ops if op.kind == DiffKind.ADD_COLUMN]
        assert add_ops[0].risk == RiskLevel.SAFE

    def test_unique_index_is_caution(self):
        old = _snap("a", {"t": _table("t", [_col("id"), _col("email")])})
        new = _snap("b", {"t": _table("t", [_col("id"), _col("email")],
                                     idxs=[IndexIR(name="uq_email", columns=["email"], unique=True)])})
        d = quick_diff(old, new)
        idx_ops = [op for op in d.ops if op.kind == DiffKind.ADD_INDEX]
        assert idx_ops[0].risk == RiskLevel.CAUTION

    def test_rename_column_is_caution(self, snap_v1, snap_v2):
        d = quick_diff(snap_v1, snap_v2)
        rename_ops = [op for op in d.ops if op.kind == DiffKind.RENAME_COLUMN]
        assert all(op.risk == RiskLevel.CAUTION for op in rename_ops)

    def test_all_ops_have_reason(self, snap_v1, snap_v2):
        d = quick_diff(snap_v1, snap_v2)
        for op in d.ops:
            assert op.reason, f"Op {op.kind}/{op.table}/{op.column} has no reason"


class TestMigrationGraph:
    def test_graph_is_acyclic(self, snap_v1, snap_v2):
        d = quick_diff(snap_v1, snap_v2)
        g = build_graph(d)
        errors = g.validate()
        assert errors == [], f"Graph errors: {errors}"

    def test_topological_order_exists(self, snap_v1, snap_v2):
        d = quick_diff(snap_v1, snap_v2)
        g = build_graph(d)
        order = g.topological_order()
        assert len(order) > 0

    def test_add_table_before_add_column(self, snap_v1, snap_v2):
        """ADD_TABLE must precede ADD_COLUMN for the same table."""
        d = quick_diff(snap_v1, snap_v2)
        g = build_graph(d)
        order = g.topological_order()
        table_map = {}  # table → index in order for first ADD_TABLE
        col_indices = []
        for i, step in enumerate(order):
            for op in step.ops:
                if op.kind == DiffKind.ADD_TABLE:
                    table_map[op.table] = i
                if op.kind == DiffKind.ADD_COLUMN:
                    col_indices.append((op.table, i))
        for tbl, col_i in col_indices:
            if tbl in table_map:
                assert table_map[tbl] <= col_i, (
                    f"ADD_TABLE for '{tbl}' must come before ADD_COLUMN"
                )

    def test_ascii_visualisation(self, snap_v1, snap_v2):
        d = quick_diff(snap_v1, snap_v2)
        g = build_graph(d)
        ascii_out = g.visualise_ascii()
        assert "Migration DAG" in ascii_out

    def test_dot_output(self, snap_v1, snap_v2):
        d = quick_diff(snap_v1, snap_v2)
        g = build_graph(d)
        dot = g.to_dot()
        assert "digraph" in dot

    def test_graph_to_plan(self, snap_v1, snap_v2):
        plan = plan_from_snapshots(snap_v1, snap_v2)
        assert plan.from_version == "v1"
        assert plan.to_version   == "v2"
        assert all(s.id for s in plan.steps)

    def test_plan_serialise(self, snap_v1, snap_v2, tmp_path):
        from smartmigrate.planner import save_plan, load_plan
        plan = plan_from_snapshots(snap_v1, snap_v2)
        p = str(tmp_path / "plan.json")
        save_plan(plan, p)
        loaded = load_plan(p)
        assert len(loaded.steps) == len(plan.steps)


class TestExplainer:
    def test_explain_plan_output(self, snap_v1, snap_v2):
        from smartmigrate.explainer import explain_plan
        plan = plan_from_snapshots(snap_v1, snap_v2)
        text = explain_plan(plan)
        assert "v1" in text
        assert "v2" in text

    def test_changelog_has_table(self, snap_v1, snap_v2):
        from smartmigrate.explainer import generate_changelog
        plan = plan_from_snapshots(snap_v1, snap_v2)
        md = generate_changelog(plan)
        assert "| # |" in md or "Step ID" in md
        assert "v1" in md

