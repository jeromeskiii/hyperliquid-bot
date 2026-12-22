# Repository map

`hlbot` is a Python 3.11+ Hyperliquid paper/live bot with offline backtesting.
It owns this investigation; the BlackSmith/AIOS/Sentinel repos are not involved.
`hlbot/cli.py` exposes `hlbot`; `pyproject.toml` declares setuptools packaging,
pytest, core exchange dependencies, and optional analyzer dependencies.
`tests/` holds pytest tests; `docs/` holds research and operational notes.
`.venv/`, `config.toml`, `data/`, and `keys/` are local ignored areas.
Focused check: `.venv/bin/python -m pytest tests/test_backtest_integrity.py`.
