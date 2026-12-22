# Tests for the daily boundary investigation

Run `.venv/bin/python -m pytest tests/test_daily_decision_boundary.py`.
Cases cover completion/publication boundaries, price eligibility, fixed cutoffs,
missing closes, duplicates, invalid visible prices, offsets, and UTC duration.
Redacted packets are separately labeled by two blinded reviewer agents.
Pytest settings are in `pyproject.toml`. No lint/typecheck command is declared.
The architect-validation-gate skill was not found in either skills root during
the preceding repository investigation; use the detected pytest configuration.
