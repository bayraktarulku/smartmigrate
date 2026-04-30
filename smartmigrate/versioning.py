"""
Migration Versioning
====================

Manages versioned migration files — the equivalent of Alembic's
``versions/`` directory and ``alembic_version`` table, but file-based.

Each generated migration gets a revision ID built from:
    ``YYYYMMDD_HHMMSS_<slug>``

Files produced per revision
---------------------------
  <rev_id>.up.sql        -- forward migration SQL
  <rev_id>.down.sql      -- rollback SQL
  <rev_id>.changelog.md  -- human-readable explanation
  <rev_id>.plan.json     -- full MigrationPlan (machine-readable)

History file
------------
``smartmigrate_versions.json`` in the output directory records every
generated revision and whether it has been applied.

Typical usage
-------------
    from smartmigrate.versioning import MigrationRegistry

    registry = MigrationRegistry("migrations/smartmigrate")
    rev = registry.new_revision("add_fee_columns")
    # write files ...
    registry.save()
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from pydantic import BaseModel, Field

# ─────────────────────────────────────────────────────
# Revision model
# ─────────────────────────────────────────────────────

class Revision(BaseModel):
    id: str                          # e.g. "20260429_130500_add_fee_columns"
    message: str
    from_version: str                # DB snapshot label
    to_version: str                  # Model snapshot label
    generated_at: str
    applied: bool = False
    apply_at: Optional[str] = None   # timestamp when it was applied
    files: List[str] = Field(default_factory=list)
    risk_summary: dict = Field(default_factory=dict)  # {safe:n, caution:n, danger:n}

    @property
    def slug(self) -> str:
        return self.id


class MigrationRegistry(BaseModel):
    """Persistent registry of all SmartMigrate revisions in a directory."""
    directory: str
    revisions: List[Revision] = Field(default_factory=list)

    class Config:
        arbitrary_types_allowed = True

    # ── Persistence ──────────────────────────────────

    @classmethod
    def load(cls, directory: str) -> "MigrationRegistry":
        """Load registry from directory/smartmigrate_versions.json."""
        path = Path(directory) / "smartmigrate_versions.json"
        if path.exists():
            data = json.loads(path.read_text())
            return cls(directory=directory, revisions=[Revision(**r) for r in data.get("revisions", [])])
        return cls(directory=directory)

    def save(self) -> None:
        """Persist registry to directory/smartmigrate_versions.json."""
        path = Path(self.directory) / "smartmigrate_versions.json"
        Path(self.directory).mkdir(parents=True, exist_ok=True)
        try:
            revs = [r.model_dump() for r in self.revisions]   # pydantic v2
        except AttributeError:
            revs = [r.dict() for r in self.revisions]          # pydantic v1
        data = {"revisions": revs}
        path.write_text(json.dumps(data, indent=2))

    # ── Revision management ───────────────────────────

    def new_revision(
        self,
        message: str,
        from_version: str,
        to_version: str,
        risk_summary: dict | None = None,
    ) -> Revision:
        """Create and register a new Revision (does not write SQL files)."""
        rev_id = _make_rev_id(message)
        rev = Revision(
            id=rev_id,
            message=message,
            from_version=from_version,
            to_version=to_version,
            generated_at=datetime.utcnow().isoformat(),
            risk_summary=risk_summary or {},
        )
        self.revisions.append(rev)
        return rev

    def mark_applied(self, rev_id: str) -> None:
        for rev in self.revisions:
            if rev.id == rev_id:
                rev.applied = True
                rev.apply_at = datetime.utcnow().isoformat()
                break

    def pending(self) -> List[Revision]:
        return [r for r in self.revisions if not r.applied]

    def get(self, rev_id: str) -> Optional[Revision]:
        for r in self.revisions:
            if r.id == rev_id:
                return r
        return None


# ─────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────

def _make_rev_id(message: str) -> str:
    """Return a timestamp-prefixed slug, e.g. ``20260429_130500_add_fee_cols``."""
    ts   = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    slug = re.sub(r"[^a-z0-9]+", "_", message.lower()).strip("_")[:40]
    return f"{ts}_{slug}"


def revision_files(out_dir: str, rev_id: str) -> dict:
    """Return a dict of { kind -> absolute_path } for all files of a revision."""
    base = Path(out_dir) / rev_id
    return {
        "up":        str(base) + ".up.sql",
        "down":      str(base) + ".down.sql",
        "changelog": str(base) + ".changelog.md",
        "plan":      str(base) + ".plan.json",
    }

