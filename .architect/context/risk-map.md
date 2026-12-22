# Risk map

`backtest.py`, `broker.py`, and `risk.py` share accounting/execution assumptions;
changes need focused backtest, broker, risk, and engine validation.
Prefix isolation assumes ordered, genuinely historical input. Candle timestamps
do not describe revision/publication times. Zero-cost inputs can be intentional.
Final-bar nontrailing execution has legacy behavior tested in `test_backtest.py`;
do not change it incidentally during an investigation.
Read API, replay, and data provenance contracts more deeply before remediation.
Avoid live execution, credentials, local state, generated files and deployment
configuration. This investigation changes tests and documentation only.
