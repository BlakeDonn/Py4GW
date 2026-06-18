"""Thin widget stub - real code in py4gw/scripts/gold_liquidation (pull-safe).

Throwaway diagnostic to validate the PyTrading player-trade binding. Widget
name = filename = "PyTrading Smoke Test". Delete once trade is confirmed.
"""

import sys

SCRIPTS_DIR = r"C:\Users\17274\code\py4gw\scripts"
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

for _mod_name in [
    m for m in list(sys.modules)
    if m == "gold_liquidation" or m.startswith("gold_liquidation.")
]:
    del sys.modules[_mod_name]

from gold_liquidation.trade_smoketest import main

if __name__ == "__main__":
    main()
