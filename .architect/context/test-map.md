# Test map

Pytest is configured in `pyproject.toml`; tests live in `tests/`.
New integrity experiments: `tests/test_backtest_integrity.py`.
Relevant regression tests: `test_backtest.py`, `test_broker_state.py`, and
`test_llm_replay.py`; replay uses scripted clients and temporary test storage.
Run with `.venv/bin/python -m pytest` and explicit test paths for focused checks.
No dedicated lint/typecheck command is declared in `pyproject.toml`.
The requested architect-validation-gate skill was absent from both skills roots.
