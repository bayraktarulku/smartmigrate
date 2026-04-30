"""
Migration Explainer
===================

Turns a MigrationPlan into readable output: step-by-step descriptions,
risk labels, rename confidence scores, and a Markdown changelog.
"""

from __future__ import annotations

from .models import DiffKind, MigrationPlan, MigrationStep, RiskLevel

# ─────────────────────────────────────────────────────
# Risk label helpers
# ─────────────────────────────────────────────────────

_RISK_LABEL = {
    RiskLevel.SAFE:    "[ SAFE ]",
    RiskLevel.CAUTION: "[CAUTION]",
    RiskLevel.DANGER:  "[DANGER]",
}

_KIND_VERB = {
    DiffKind.ADD_TABLE:     "Create table",
    DiffKind.DROP_TABLE:    "Drop table",
    DiffKind.RENAME_TABLE:  "Rename table",
    DiffKind.ADD_COLUMN:    "Add column",
    DiffKind.DROP_COLUMN:   "Drop column",
    DiffKind.RENAME_COLUMN: "Rename column",
    DiffKind.MODIFY_COLUMN: "Modify column",
    DiffKind.ADD_INDEX:     "Create index",
    DiffKind.DROP_INDEX:    "Drop index",
    DiffKind.ADD_FK:        "Add foreign key",
    DiffKind.DROP_FK:       "Drop foreign key",
}


# ─────────────────────────────────────────────────────
# Per-step explanation
# ─────────────────────────────────────────────────────

def explain_step(step: MigrationStep) -> str:
    """Return a multi-line human-readable explanation for a single step."""
    lines = []
    risk_label = _RISK_LABEL.get(step.risk, "[UNKNOWN]")
    lines.append(f"{risk_label} {step.description}")

    for op in step.ops:
        verb = _KIND_VERB.get(op.kind, op.kind.value)
        tgt  = op.column or op.table
        lines.append(f"   - {verb}: {tgt}")

        if op.reason and op.reason != step.description:
            lines.append(f"     Why: {op.reason}")

        if op.suggestion:
            lines.append(f"     Suggestion: {op.suggestion}")

        # Rename: highlight similarity score
        score = op.details.get("similarity_score")
        if score is not None:
            confidence = "high" if score >= 0.85 else "medium" if score >= 0.72 else "low"
            lines.append(
                f"     Rename confidence: {round(score * 100, 1)}% ({confidence})"
            )

        # SQL preview
        if step.sql_up:
            lines.append("     SQL:")
            for stmt in step.sql_up[:2]:  # show first 2 stmts
                lines.append(f"       {stmt}")
            if len(step.sql_up) > 2:
                lines.append(f"       ... +{len(step.sql_up) - 2} more statement(s)")

    if step.depends_on:
        lines.append(f"   Depends on: {', '.join(step.depends_on)}")

    return "\n".join(lines)


# ─────────────────────────────────────────────────────
# Full plan explanation
# ─────────────────────────────────────────────────────

def explain_plan(plan: MigrationPlan, verbose: bool = False) -> str:
    """Return a full explanation of all steps in execution order."""
    lines = [
        "=" * 60,
        f"  Migration Plan: {plan.from_version} -> {plan.to_version}",
        f"  Generated at : {plan.generated_at}",
        f"  Total steps  : {len(plan.steps)}",
        f"  Safe         : {'YES' if plan.is_safe else 'NO (contains DANGER steps)'}",
        "=" * 60,
        "",
    ]

    safe_count    = sum(1 for s in plan.steps if s.risk == RiskLevel.SAFE)
    caution_count = sum(1 for s in plan.steps if s.risk == RiskLevel.CAUTION)
    danger_count  = sum(1 for s in plan.steps if s.risk == RiskLevel.DANGER)

    lines.append("Risk summary:")
    lines.append(f"  SAFE    : {safe_count}")
    lines.append(f"  CAUTION : {caution_count}")
    lines.append(f"  DANGER  : {danger_count}")
    lines.append("")

    if danger_count > 0:
        lines.append("DANGER steps present — check the changelog before running.")
        lines.append("")

    for i, step in enumerate(plan.steps, 1):
        lines.append(f"Step {i}/{len(plan.steps)}  [{step.id}]")
        lines.append(explain_step(step))
        if verbose and step.sql_up:
            lines.append("  Full SQL (UP):")
            for stmt in step.sql_up:
                lines.append(f"    {stmt}")
        lines.append("")

    return "\n".join(lines)


# ─────────────────────────────────────────────────────
# Markdown changelog generator
# ─────────────────────────────────────────────────────

def generate_changelog(plan: MigrationPlan) -> str:
    """
    Generate a Markdown changelog entry for the migration.
    Suitable for committing as ``migrations/CHANGELOG_<version>.md``.
    """
    lines = [
        f"# Migration: `{plan.from_version}` -> `{plan.to_version}`",
        "",
        f"> Generated at: {plan.generated_at}",
        "",
        "## Summary",
        "",
    ]

    danger_steps  = [s for s in plan.steps if s.risk == RiskLevel.DANGER]
    caution_steps = [s for s in plan.steps if s.risk == RiskLevel.CAUTION]
    safe_steps    = [s for s in plan.steps if s.risk == RiskLevel.SAFE]

    if danger_steps:
        lines.append("### Danger — Requires Manual Review")
        lines.append("")
        for step in danger_steps:
            lines.append(f"- **[{step.id}]** {step.description}")
            for op in step.ops:
                if op.suggestion:
                    lines.append(f"  - _{op.suggestion}_")
        lines.append("")

    if caution_steps:
        lines.append("### Caution — Review Before Applying")
        lines.append("")
        for step in caution_steps:
            lines.append(f"- **[{step.id}]** {step.description}")
        lines.append("")

    if safe_steps:
        lines.append("### Safe Changes")
        lines.append("")
        for step in safe_steps:
            lines.append(f"- **[{step.id}]** {step.description}")
        lines.append("")

    lines.append("## Execution Order (DAG topological sort)")
    lines.append("")
    lines.append("| # | Step ID | Risk | Description |")
    lines.append("|---|---------|------|-------------|")
    for i, step in enumerate(plan.steps, 1):
        lines.append(
            f"| {i} | `{step.id}` | {step.risk.value} | {step.description[:60]} |"
        )
    lines.append("")

    return "\n".join(lines)

