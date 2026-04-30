# Cleanup — Files to Remove After First Push

The root directory contains legacy module files that are duplicates of the
`smartmigrate/` package. They exist to keep pytest working before the package
is properly installed, but should be removed once you push to GitHub and set up
a development install.

## Files safe to delete

```bash
# Run from the project root
git rm cli.py differ.py explainer.py graph.py \
       planner.py rename_detector.py safety.py \
       snapshot.py sql_generator.py versioning.py \
       __main__.py
```

Keep these root-level files:
- `main.py`          — entry-point wrapper
- `demo.py`          — standalone demo script
- `models.py`        — used by pytest (root-level import chain)
- `__init__.py`      — keeps pytest happy (can be emptied later)
- `conftest.py`      — pytest path Fix
- `pyproject.toml`   — packaging config
- `README.md`        — documentation
- `LICENSE`          — MIT license
- `.gitignore`       — git ignore rules
- `requirements.txt` — dependency list
- `smartmigrate_article_tr.md` — Medium article
- `snap_dev.json`, `snap_prod.json` — example snapshots
- `tests/`           — test suite
- `smartmigrate/`    — installable package

## After deletion

Re-run tests to confirm nothing broke:

```bash
pip install -e .
pytest
```

