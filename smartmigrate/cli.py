"""
SmartMigrate CLI
================

Usage:
    python -m smartmigrate [COMMAND] [OPTIONS]

Commands
--------
  snapshot       Capture a SchemaSnapshot from SQLAlchemy models or a live DB URL.
  diff           Compare two snapshot files and print the detected changes.
  plan           Build and display a MigrationPlan (dry-run by default).
  generate       Write SQL migration files (.up.sql / .down.sql).
  changelog      Generate a Markdown changelog from a plan file.
  graph          Print the migration DAG (ASCII or Graphviz DOT).
  autogenerate   Compare live DB against models and generate versioned migrations.
  history        Show generated revision history.

Examples
--------
  # Capture model snapshot
  smartmigrate snapshot --package app.models --version dev --out snapshots/dev.json

  # Compare snapshots
  smartmigrate diff snapshots/prod.json snapshots/dev.json

  # Build safe plan (dry-run)
  smartmigrate plan snapshots/prod.json snapshots/dev.json

  # Generate SQL files
  smartmigrate generate snapshots/prod.json snapshots/dev.json --out migrations/

  # Show migration DAG
  smartmigrate graph snapshots/prod.json snapshots/dev.json
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from . import explainer
from . import planner
from .graph import build_graph
from .models import RiskLevel
from .snapshot import load_snapshot, save_snapshot, snapshot_from_models, snapshot_from_url
from .versioning import MigrationRegistry, revision_files

app    = typer.Typer(name="smartmigrate", help=__doc__, add_completion=False)
console = Console()


# ─────────────────────────────────────────────────────
# Shared helpers
# ─────────────────────────────────────────────────────

_RISK_STYLE = {
    RiskLevel.SAFE:    "green",
    RiskLevel.CAUTION: "yellow",
    RiskLevel.DANGER:  "bold red",
}


def _risk_badge(risk: RiskLevel) -> Text:
    style = _RISK_STYLE[risk]
    return Text(risk.value.upper(), style=style)


def _abort_on_danger(plan, *, allow_danger: bool) -> None:
    if not allow_danger and not plan.is_safe:
        console.print(
            Panel(
                "[bold red]Plan contains DANGER operations.[/bold red]\n"
                "Use [bold]--allow-danger[/bold] to proceed anyway.\n"
                "Run [bold]smartmigrate plan[/bold] for details.",
                title="[red]Aborted[/red]",
                border_style="red",
            )
        )
        raise typer.Exit(code=1)


# ─────────────────────────────────────────────────────
# snapshot
# ─────────────────────────────────────────────────────

@app.command()
def snapshot(
    package: str = typer.Option(
        ..., "--package", "-p", help="Python package to scan, e.g. app.models"
    ),
    version: str = typer.Option("dev", "--version", "-v", help="Snapshot version label"),
    out: str = typer.Option(
        "snapshot.json", "--out", "-o", help="Output JSON file path"
    ),
    workspace: Optional[str] = typer.Option(
        None, "--workspace", "-w",
        help="Root directory to add to sys.path (default: current directory)",
    ),
    dialect: str = typer.Option("mysql", "--dialect", help="SQL dialect"),
    db_url: Optional[str] = typer.Option(
        None, "--db-url",
        help="If given, capture snapshot from the live DB instead of model classes.",
    ),
):
    """Capture a SchemaSnapshot from SQLAlchemy model classes or a live database."""
    ws = workspace or str(Path.cwd())

    if db_url:
        with console.status("[bold green]Connecting to database..."):
            try:
                snap = snapshot_from_url(db_url, version=version)
            except ConnectionError as exc:
                console.print(f"[bold red]Connection error:[/bold red]\n{exc}")
                raise typer.Exit(1)
            except Exception as exc:
                console.print(f"[bold red]Error:[/bold red] {exc}")
                raise typer.Exit(1)
    else:
        with console.status(f"[bold green]Scanning {package}..."):
            try:
                snap = snapshot_from_models(package, version=version, dialect=dialect, workspace_root=ws)
            except Exception as exc:
                console.print(f"[bold red]Error:[/bold red] {exc}")
                raise typer.Exit(1)

    save_snapshot(snap, out)

    table = Table(title=f"Snapshot: {version} (source: {snap.source})", box=box.ROUNDED)
    table.add_column("Table", style="cyan")
    table.add_column("Columns", justify="right")
    table.add_column("Indexes", justify="right")

    for tname, tbl in sorted(snap.tables.items()):
        table.add_row(tname, str(len(tbl.columns)), str(len(tbl.indexes)))

    console.print(table)
    console.print(f"\n[green]Snapshot saved to [bold]{out}[/bold][/green]")


# ─────────────────────────────────────────────────────
# diff
# ─────────────────────────────────────────────────────

@app.command()
def diff(
    old_snapshot: str = typer.Argument(..., help="Path to baseline snapshot JSON"),
    new_snapshot: str = typer.Argument(..., help="Path to target snapshot JSON"),
    no_renames: bool = typer.Option(False, "--no-renames", help="Disable rename detection"),
    show_safe: bool = typer.Option(True, "--show-safe/--hide-safe"),
):
    """Compare two snapshots and display detected schema changes."""
    old = load_snapshot(old_snapshot)
    new = load_snapshot(new_snapshot)

    schema_diff = planner.quick_diff(old, new, detect_renames=not no_renames)

    if not schema_diff.ops:
        console.print("[green]No schema differences detected.[/green]")
        return

    table = Table(
        title=f"Schema Diff: {old.version} -> {new.version}",
        box=box.ROUNDED,
        show_lines=True,
    )
    table.add_column("Kind", style="bold")
    table.add_column("Table", style="cyan")
    table.add_column("Column / Detail")
    table.add_column("Risk")
    table.add_column("Why", max_width=55, no_wrap=False)

    for op in schema_diff.ops:
        if op.risk == RiskLevel.SAFE and not show_safe:
            continue
        detail = op.column or op.new_name or ""
        table.add_row(
            op.kind.value,
            op.table,
            detail,
            _risk_badge(op.risk),
            op.reason[:120],
        )

    console.print(table)

    from .safety import safety_report
    report = safety_report(schema_diff)
    console.print(
        f"\nTotal: {report['total_ops']} ops  |  "
        f"[green]{report['risk_counts']['safe']} safe[/green]  "
        f"[yellow]{report['risk_counts']['caution']} caution[/yellow]  "
        f"[red]{report['risk_counts']['danger']} danger[/red]"
    )


# ─────────────────────────────────────────────────────
# plan
# ─────────────────────────────────────────────────────

@app.command()
def plan(
    old_snapshot: str = typer.Argument(...),
    new_snapshot: str = typer.Argument(...),
    dialect: str = typer.Option("mysql", "--dialect"),
    no_renames: bool = typer.Option(False, "--no-renames"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
    allow_danger: bool = typer.Option(False, "--allow-danger"),
    save: Optional[str] = typer.Option(None, "--save", "-s", help="Save plan to JSON file"),
):
    """Build and display a full MigrationPlan (dry-run)."""
    old = load_snapshot(old_snapshot)
    new = load_snapshot(new_snapshot)

    with console.status("[bold green]Building migration graph..."):
        migration_plan = planner.plan_from_snapshots(
            old, new, dialect=dialect, detect_renames=not no_renames
        )

    if not migration_plan.steps:
        console.print("[green]Nothing to migrate.[/green]")
        return

    _abort_on_danger(migration_plan, allow_danger=allow_danger)

    text = explainer.explain_plan(migration_plan, verbose=verbose)
    console.print(Panel(
        text,
        title=f"[bold]Migration Plan[/bold]: {old.version} -> {new.version}",
        border_style="blue",
    ))

    if save:
        planner.save_plan(migration_plan, save)
        console.print(f"\n[green]Plan saved to [bold]{save}[/bold][/green]")


# ─────────────────────────────────────────────────────
# generate
# ─────────────────────────────────────────────────────

@app.command()
def generate(
    old_snapshot: str = typer.Argument(...),
    new_snapshot: str = typer.Argument(...),
    out: str = typer.Option(".", "--out", "-o", help="Output directory for SQL files"),
    dialect: str = typer.Option("mysql", "--dialect"),
    no_renames: bool = typer.Option(False, "--no-renames"),
    allow_danger: bool = typer.Option(False, "--allow-danger"),
    with_changelog: bool = typer.Option(True, "--changelog/--no-changelog"),
):
    """Generate .up.sql, .down.sql, and optionally a Markdown changelog."""
    old = load_snapshot(old_snapshot)
    new = load_snapshot(new_snapshot)

    with console.status("[bold green]Generating SQL..."):
        migration_plan = planner.plan_from_snapshots(
            old, new, dialect=dialect, detect_renames=not no_renames
        )

    if not migration_plan.steps:
        console.print("[green]No SQL to generate.[/green]")
        return

    _abort_on_danger(migration_plan, allow_danger=allow_danger)

    out_dir = Path(out)
    out_dir.mkdir(parents=True, exist_ok=True)

    slug = f"{old.version}_to_{new.version}".replace("/", "_").replace(" ", "_")

    up_path   = out_dir / f"{slug}.up.sql"
    down_path = out_dir / f"{slug}.down.sql"

    up_sql   = planner.render_sql_file(migration_plan, direction="up")
    down_sql = planner.render_sql_file(migration_plan, direction="down")

    up_path.write_text(up_sql)
    down_path.write_text(down_sql)

    console.print(f"[green]UP   migration: [bold]{up_path}[/bold][/green]")
    console.print(f"[green]DOWN migration: [bold]{down_path}[/bold][/green]")

    if with_changelog:
        md_path = out_dir / f"{slug}.changelog.md"
        md_path.write_text(explainer.generate_changelog(migration_plan))
        console.print(f"[green]Changelog     : [bold]{md_path}[/bold][/green]")

    # Preview first 20 lines
    console.print("\n[bold]Preview (UP):[/bold]")
    preview = "\n".join(up_sql.splitlines()[:20])
    console.print(Syntax(preview, "sql", theme="monokai", line_numbers=True))


# ─────────────────────────────────────────────────────
# changelog  (from plan file)
# ─────────────────────────────────────────────────────

@app.command()
def changelog(
    plan_file: str = typer.Argument(..., help="Path to a saved plan.json"),
    out: Optional[str] = typer.Option(None, "--out", "-o", help="Output .md file"),
):
    """Generate a Markdown changelog from a saved plan file."""
    migration_plan = planner.load_plan(plan_file)
    md = explainer.generate_changelog(migration_plan)
    if out:
        Path(out).write_text(md)
        console.print(f"[green]Changelog written to [bold]{out}[/bold][/green]")
    else:
        console.print(Syntax(md, "markdown", theme="monokai"))


# ─────────────────────────────────────────────────────
# graph
# ─────────────────────────────────────────────────────

@app.command()
def graph(
    old_snapshot: str = typer.Argument(...),
    new_snapshot: str = typer.Argument(...),
    dialect: str = typer.Option("mysql", "--dialect"),
    format: str = typer.Option("ascii", "--format", "-f", help="ascii | dot"),
    out: Optional[str] = typer.Option(None, "--out", "-o", help="Write DOT file"),
    no_renames: bool = typer.Option(False, "--no-renames"),
):
    """Visualise the migration DAG (ASCII table or Graphviz DOT)."""
    old = load_snapshot(old_snapshot)
    new = load_snapshot(new_snapshot)

    from . import safety as safety_mod
    from . import differ

    raw   = differ.diff_snapshots(old, new, detect_renames=not no_renames)
    anno  = safety_mod.annotate(raw)
    g     = build_graph(anno, dialect=dialect)

    errors = g.validate()
    if errors:
        for e in errors:
            console.print(f"[red]Graph error:[/red] {e}")
        raise typer.Exit(1)

    if format == "dot":
        dot = g.to_dot()
        if out:
            Path(out).write_text(dot)
            console.print(f"[green]DOT file saved to [bold]{out}[/bold][/green]")
        else:
            console.print(dot)
    else:
        console.print(Panel(g.visualise_ascii(), title="Migration DAG", border_style="cyan"))

        tbl = Table(title="Step Summary", box=box.SIMPLE)
        tbl.add_column("Step ID", style="dim")
        tbl.add_column("Risk")
        tbl.add_column("Description", max_width=60)

        for step in g.topological_order():
            tbl.add_row(step.id, _risk_badge(step.risk), step.description[:60])
        console.print(tbl)


# ─────────────────────────────────────────────────────
# autogenerate
# ─────────────────────────────────────────────────────

@app.command()
def autogenerate(
    package: str = typer.Option(
        ..., "--package", "-p",
        help="SQLAlchemy models package, e.g. app.models",
    ),
    db_url: Optional[str] = typer.Option(
        None, "--db-url",
        help="Live DB URL. Falls back to DATABASE_URL env var.",
    ),
    from_db_snapshot: Optional[str] = typer.Option(
        None, "--from-db-snapshot",
        help="Use a saved DB snapshot JSON instead of connecting to the live DB.",
    ),
    message: str = typer.Option(
        "auto", "--message", "-m",
        help="Short description, used in the migration filename.",
    ),
    out: str = typer.Option(
        "migrations/smartmigrate", "--out", "-o",
        help="Output directory for migration files.",
    ),
    dialect: str = typer.Option("mysql", "--dialect"),
    workspace: Optional[str] = typer.Option(
        None, "--workspace", "-w",
        help="Project root added to sys.path (default: current dir).",
    ),
    allow_danger: bool = typer.Option(
        False, "--allow-danger",
        help="Generate files even when DANGER operations are detected.",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run",
        help="Show the diff and plan without writing any files.",
    ),
    save_snapshots: bool = typer.Option(
        False, "--save-snapshots",
        help="Also write db.json and model.json snapshot files.",
    ),
):
    """
    Compare the live database against your SQLAlchemy models and generate
    a versioned migration (like ``alembic revision --autogenerate``).

    \b
    Flow:
      1. Snapshot DB   via sqlalchemy.inspect  -> current state
         (or --from-db-snapshot <file> to skip the live connection)
      2. Snapshot models offline               -> desired state
      3. Diff: DB -> Models  (rename-aware)
      4. Safety analysis
      5. Write  <timestamp>_<message>.up.sql
                <timestamp>_<message>.down.sql
                <timestamp>_<message>.changelog.md
                <timestamp>_<message>.plan.json
    """
    import os

    ws = workspace or str(Path.cwd())
    out_dir = Path(out)
    out_dir.mkdir(parents=True, exist_ok=True)

    # Step 1: DB Snapshot
    console.rule("[bold blue]Step 1 — Snapshot: Live Database[/bold blue]")

    if from_db_snapshot:
        with console.status(f"[bold green]Loading DB snapshot from {from_db_snapshot}..."):
            snap_db = load_snapshot(from_db_snapshot)
        console.print(
            f"[green]DB snapshot loaded[/green]: "
            f"[cyan]{len(snap_db.tables)}[/cyan] tables from [dim]{from_db_snapshot}[/dim]"
        )
    else:
        resolved_url = db_url
        if not resolved_url:
            resolved_url = (
                os.getenv("DATABASE_URL")
                or os.getenv("SQLALCHEMY_DATABASE_URI")
                or os.getenv("DB_URL")
            )
        if not resolved_url:
            try:
                from .snapshot import _install_offline_stubs
                _install_offline_stubs(ws)
                import importlib
                cfg_mod = importlib.import_module("app.config")
                cfg_settings = getattr(cfg_mod, "settings", None)
                resolved_url = getattr(cfg_settings, "SQLALCHEMY_DATABASE_URI", None) if cfg_settings else None
            except Exception:
                resolved_url = None

        if not resolved_url:
            console.print(
                "[bold red]Error:[/bold red] No DB URL found.\n\n"
                "Options:\n"
                "  [bold]--db-url[/bold] 'mysql://user:pass@host:port/dbname'\n"
                "  [bold]--from-db-snapshot[/bold] path/to/db.json  (offline mode)\n"
                "  env var [bold]DATABASE_URL[/bold] or [bold]SQLALCHEMY_DATABASE_URI[/bold]"
            )
            raise typer.Exit(1)

        with console.status("[bold green]Connecting and reflecting DB schema..."):
            try:
                snap_db = snapshot_from_url(resolved_url, version="db")
            except ConnectionError as exc:
                console.print(
                    f"[bold red]DB connection failed:[/bold red]\n{exc}\n\n"
                    "[dim]Tip: save a DB snapshot first when connected, then use "
                    "[bold]--from-db-snapshot[/bold] for offline use:[/dim]\n"
                    f"  smartmigrate snapshot --db-url <url> --out db.json\n"
                    f"  smartmigrate autogenerate -p {package} --from-db-snapshot db.json"
                )
                raise typer.Exit(1)

        console.print(
            f"[green]DB snapshot[/green]: "
            f"[cyan]{len(snap_db.tables)}[/cyan] tables via [dim]{snap_db.dialect}[/dim]"
        )

    # Step 2: Model Snapshot
    console.rule("[bold blue]Step 2 — Snapshot: SQLAlchemy Models[/bold blue]")
    with console.status(f"[bold green]Scanning {package}..."):
        try:
            snap_model = snapshot_from_models(
                package, version="model", dialect=dialect, workspace_root=ws
            )
        except Exception as exc:
            console.print(f"[bold red]Model scan failed:[/bold red] {exc}")
            raise typer.Exit(1)

    console.print(
        f"[green]Model snapshot[/green]: "
        f"[cyan]{len(snap_model.tables)}[/cyan] tables from [dim]{package}[/dim]"
    )

    if save_snapshots:
        save_snapshot(snap_db,    str(out_dir / "db.json"))
        save_snapshot(snap_model, str(out_dir / "model.json"))
        console.print(f"[dim]  Snapshots saved: {out_dir}/db.json, model.json[/dim]")

    # Step 3: Diff DB -> Model
    console.rule("[bold blue]Step 3 — Diff: DB -> Model[/bold blue]")
    diff_result = planner.quick_diff(snap_db, snap_model)

    if not diff_result.ops:
        console.print("[bold green]Database and models are in sync — nothing to generate.[/bold green]")
        return

    from .safety import safety_report
    report = safety_report(diff_result)

    tbl_w = Table(title="Changes: DB -> Model", box=box.ROUNDED, show_lines=True)
    tbl_w.add_column("Kind",   style="bold")
    tbl_w.add_column("Table",  style="cyan")
    tbl_w.add_column("Column")
    tbl_w.add_column("Risk")
    tbl_w.add_column("Why", max_width=50)
    for op in diff_result.ops:
        tbl_w.add_row(
            op.kind.value, op.table, op.column or op.new_name or "",
            _risk_badge(op.risk), op.reason[:90],
        )
    console.print(tbl_w)
    console.print(
        f"\n[bold]Summary:[/bold]  "
        f"[green]{report['risk_counts']['safe']} safe[/green]  |  "
        f"[yellow]{report['risk_counts']['caution']} caution[/yellow]  |  "
        f"[red]{report['risk_counts']['danger']} danger[/red]"
    )

    # Step 4: Build plan
    console.rule("[bold blue]Step 4 — Migration Plan[/bold blue]")
    migration_plan = planner.plan_from_snapshots(snap_db, snap_model, dialect=dialect)
    text = explainer.explain_plan(migration_plan)
    console.print(Panel(text, border_style="blue"))

    if dry_run:
        console.print("[bold yellow]Dry-run mode — no files written.[/bold yellow]")
        return

    if not allow_danger and report["risk_counts"]["danger"] > 0:
        console.print(
            "[bold red]Aborting: DANGER operations detected.\n"
            "Pass [bold]--allow-danger[/bold] to generate files anyway.[/bold red]"
        )
        raise typer.Exit(1)

    # Step 5: Write versioned files
    console.rule("[bold blue]Step 5 — Writing Migration Files[/bold blue]")
    registry = MigrationRegistry.load(str(out_dir))
    rev = registry.new_revision(
        message=message,
        from_version="db",
        to_version="model",
        risk_summary=report["risk_counts"],
    )
    files = revision_files(str(out_dir), rev.id)
    rev.files = list(files.values())

    Path(files["up"]).write_text(planner.render_sql_file(migration_plan, direction="up"))
    Path(files["down"]).write_text(planner.render_sql_file(migration_plan, direction="down"))
    Path(files["changelog"]).write_text(explainer.generate_changelog(migration_plan))
    planner.save_plan(migration_plan, files["plan"])
    registry.save()

    console.print(f"[green]UP        [/green] {files['up']}")
    console.print(f"[green]DOWN      [/green] {files['down']}")
    console.print(f"[green]Changelog [/green] {files['changelog']}")
    console.print(f"[green]Plan      [/green] {files['plan']}")
    console.print(
        f"\n[bold green]Revision ID: [cyan]{rev.id}[/cyan][/bold green]\n"
        f"[dim]History: {out_dir}/smartmigrate_versions.json[/dim]"
    )
    if report["risk_counts"]["danger"] > 0:
        console.print(
            f"\n[bold red]Review DANGER steps before applying:[/bold red]\n"
            f"   -> [dim]{files['changelog']}[/dim]"
        )


# ─────────────────────────────────────────────────────
# history
# ─────────────────────────────────────────────────────

@app.command()
def history(
    out: str = typer.Option(
        "migrations/smartmigrate", "--out", "-o",
        help="Migration directory to read history from.",
    ),
):
    """Show the revision history (applied / pending)."""
    registry = MigrationRegistry.load(out)

    if not registry.revisions:
        console.print("[yellow]No revisions found.[/yellow]  Run [bold]autogenerate[/bold] first.")
        return

    tbl = Table(title="SmartMigrate Revision History", box=box.ROUNDED)
    tbl.add_column("Revision ID",  style="cyan")
    tbl.add_column("Message")
    tbl.add_column("DB->Model")
    tbl.add_column("Generated At", style="dim")
    tbl.add_column("Status")

    for rev in registry.revisions:
        status = "[green]applied[/green]" if rev.applied else "[yellow]pending[/yellow]"
        tbl.add_row(
            rev.id,
            rev.message,
            f"{rev.from_version} -> {rev.to_version}",
            rev.generated_at[:19],
            status,
        )
    console.print(tbl)
    console.print(
        f"\n[dim]Pending: {len(registry.pending())}  |  "
        f"Applied: {len([r for r in registry.revisions if r.applied])}[/dim]"
    )


# ─────────────────────────────────────────────────────
# Entry-point
# ─────────────────────────────────────────────────────

def main():
    app()


if __name__ == "__main__":
    main()

