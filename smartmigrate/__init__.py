"""
SmartMigrate - DAG-based schema migration engine for SQLAlchemy projects.

Detects schema drift between SQLAlchemy models and a live database,
classifies each change by risk level, and generates versioned SQL migration files.

Features:
  - Rename detection: identifies renames instead of generating DROP/CREATE pairs
  - DAG-based migration graph: dependency-aware execution ordering via networkx
  - Safety classification: every operation is annotated with risk level and rationale
  - Offline model inspection: no live database connection required for model snapshots
"""

__version__ = "0.1.0"
__author__ = "Ulku Bayraktar"

